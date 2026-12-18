"""loop.py — the conveyor's BRAIN: the fixed ``CO → AU ⇄ CO → SU`` turn loop (COPY-adapt).

This is ``crew/engine_a.py``'s proven state machine COPIED into the train and STRIPPED to the
one pipeline the conveyor runs:

    brief CO → CO codes/commits → AU audits → (NEEDS_FIX ⇄ CO) → PASS → SU verifies
      → PASS → SHIPPED (branch-ready, or merged when the toggle is ON) / terminal ⛔ on a blocker

What carried over verbatim (the parts that saved real crews — the goal says DO NOT simplify
them away): the AND turn-detection rule (settled-idle **and** a new log entry/verdict from the
acting role), the IdleTimer (a working pane keeps its turn alive; only a silent one counts
down), the verdict re-nudge, and the **operator-pause self-heal** — when a gate stalls with no
verdict or a pane parks on a permission/login prompt, the loop SUSPENDS the turn timeout, keeps
polling, and auto-resumes the moment progress appears; only a generous finite backstop blocks a
truly abandoned run.

What is train-specific: the order is the fixed ``[CO, AU, SU]`` (CO non-gate handoff, AU + SU
gates); a gate NEEDS_FIX/FAIL MIRRORS onto the card (``transitions.block`` → ⛔ + verdict text)
while CO reworks and the next gate PASS ``transitions.auto_return``s it (⛔→🚂); a TERMINAL
blocker (all-aboard failure, turn timeout, operator-wait cap) leaves the card STAYING ⛔ and
ends the run; SU PASS ``transitions.ship``s it (branch-ready when the merge toggle is OFF,
recording SU's reported hash when ON). SU NEEDS_FIX routes to CO, never AU.

T4a — SU BLOCKER ADJUDICATION (the overrule lever for false blockers): a ``BLOCKER:`` no
longer exits immediately. The card mirrors ⛔ as before, then the SU gets ONE gated
adjudication turn: ``ADJUDICATION: REAL`` → terminal blocked (exactly the old behavior);
``ADJUDICATION: OVERRULED`` → ``transitions.auto_return`` (⛔→🚂) and the pipeline continues
from a CO turn whose prompt carries the SU's ruling VERBATIM. Hard guardrails: MAX ONE
overrule per run (any later blocker is terminal, no second adjudication); SU timeout / pane
gone / unparseable reply → fail-safe TERMINAL blocked (the lever can only SAVE runs, never
hang them); verdict routing (PASS/NEEDS_FIX/FAIL) is untouched.

HOLD (2026-10-20, born from run 2026-10-18_0008): the THIRD ruling, ``ADJUDICATION: HOLD`` —
the blocker is real, but an operator ruling can clear it. The run does NOT end: the card stays
⛔ ``WAITING FOR OPERATOR: <question>``, run.json reads ``held``, the driver keeps its lane lock
and its panes and polls the log with no turn timeout (:meth:`ConveyorLoop._hold_for_operator`);
only the existing operator-wait cap ends it, terminally, saying so. An ``OPERATOR RULING`` entry
from the ``operator`` role (``trainctl rule``) resumes it: ⛔→🚂 and the ruling goes VERBATIM to
the role the HOLD named (``--to CO|SU``, default CO). A ``QUESTION: OPERATOR:`` from any seat
holds the run the same way. A HOLD never spends the one overrule. :meth:`ConveyorLoop.resume`
re-enters the pipeline at a chosen role for :mod:`conveyor_engine.resume` (``trainctl resume``:
an ENDED blocked run continued on its own worktree and branch).

SECOND CODER (2026-10-24, born from runs 2026-10-20_0004 / 2026-10-21_0001, where a cheap local
coder started a large card well and then looped CO ⇄ AU with no progress): a loadout MAY name an
OPTIONAL ``CO2``. ``CO`` stays the logical pipeline STEP (``ORDER``, ``_notes``, ``_grant_floor``,
HOLD targets); the run has a physical coder SEAT that is ``CO`` until a switch and ``CO2`` after,
and every pane or log-token touch (spawn, join, nudge, tail, busy, ``tok``, ``turn_prompt``, the
fresh-spawn flag) goes through the seat (:meth:`ConveyorLoop._seat`). The switch is a
``CODER SWITCH: <reason>`` entry — ``bin/auditor switch-coder`` (filed BEFORE the NEEDS_FIX that
hands the work back) or the operator's ``trainctl switch-coder`` — read from the LOG at the top of
every coder step and when a run resumes (:meth:`ConveyorLoop._sync_coder_switch`), so it survives
a resume. On the first detection the engine audits ``coder switch: CO → CO2 — <reason>``, records
``coder_switch`` in run.json, ESC-stops coder 1's pane (left alive for reading; autoclose closes
it later) and lets no coder-1 entry route anything again. A switch filed AFTER the verdict that
routes a round leaves that round with coder 1; it takes effect at the next coder step. CO2 is
spawned lazily (same worktree and branch, a fresh session) with the coder briefing for its seat
plus a takeover note (the reason and the triggering verdict, verbatim). With nobody filing one, a
gate sending the work back more than the card's own ``coder_switch_after``, or failing that
``settings.coder_switch_after()`` (default 2), times switches by itself. A card without CO2 runs
exactly as before.

⚖ SEPARATION CONTRACT: adapted from ``crew/engine_a.py`` — never imported. It drives the board
only through ``transitions`` / ``train_store`` (the one store) and senses through this package's
own :mod:`sensing`; ``observatory.*`` core (config / holo_terminal) is an allowed shared surface.
The loop itself is SYNCHRONOUS (one departure, three panes in a fixed order — the async lock the
crew loop needs for concurrent hub work is not this loop's concern), and every dependency
(driver / sensor / clock / sleep / abort_check) is injectable so it runs deterministically in
tests with zero real panes or LLMs.
"""
from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass
from typing import Callable, Optional

import train_store
from common import popup_log, popups
from common.role_cli import long_text_hint, role_command
from observatory import actions, config, holo_terminal, ptyd_client

from . import briefings, goal_doc, panes, quota, runs, sensing, settings as _settings, transitions
from . import panel_error_antigravity as _panel_error, settings_drift

# TAIL-CHANGE ACTIVITY GUARD (live lesson, run 2026-07-11_0005): the delivery-verification
# / IdleTimer both trusted PaneState PROCESSING as the sole "pane is alive" signal, but
# opencode's busy rendering (bottom-bar spinner / 'thinking') never classifies as PROCESSING.
# A pane MID-WORK therefore read as "no activity" → the 120s re-nudge fired the turn prompt
# into a busy pane AND the IdleTimer counted a working pane toward the idle timeout. The fix is
# CLI-AGNOSTIC: fingerprint the pane tail (whitespace-normalized, last ~20 lines — same window as
# loop_engine/supervisor.py::screen_fingerprint) and treat ANY change as liveness, so no per-CLI
# busy marker is parsed. A frozen tail (no change) with no log entry still re-delivers once.
_TAIL_WINDOW_LINES = 20
# LIVENESS WINDOW (live lesson, run 2026-07-12_0003): "changed on THIS poll" is too strict a
# liveness test. A real opencode pane's spinner cycles a SMALL SET of frames, so two consecutive
# captures of a busy pane are regularly IDENTICAL (observed live: the same tail fingerprint at
# t=30s and t=33s of a running turn). An instantaneous poll-to-poll delta therefore reads a
# working pane as frozen on exactly those polls — which let the gate's premature "no verdict yet"
# operator-pause fire at a working auditor. Liveness is instead "the tail changed WITHIN the last
# _TAIL_LIVENESS_S", which rides over frame repeats. A tail that has NEVER changed is never alive,
# so a genuinely frozen pane still re-delivers on schedule (the net is not weakened).
_TAIL_LIVENESS_S = 45.0
# PROCESS-TREE LIVENESS (live lesson, run 2026-07-13_0002): the two signals above are BOTH the
# screen, and the screen lies in one specific way — a claude CLI running a LONG tool (the coder ran
# 1933 tests, ~15 min, inside one Bash call) draws a running-tool box that does not animate. The
# tail was byte-identical for the whole suite, so PaneState said IDLE and the tail window saw no
# change: the engine blocked a genuinely-working turn at 04:06, and the coder — DONE at 04:27 with
# all goals met — had to be hand-rescued off the run branch for the THIRD time.
#
# The pane's PROCESS TREE cannot be faked by a static render: a working agent's tool is a
# descendant of the pane's shell burning CPU (see :class:`sensing.ProcActivity`). So liveness is
# now "tail changed recently OR the process tree is working"; the timeout fires only when BOTH are
# quiet for the full window — a dead pane still dies on exactly the old schedule.
#
# PROCESS LIVENESS IS A WINDOW TOO — the same lesson _TAIL_LIVENESS_S learned, re-proven on the
# live seam: sampling THIS run's coder pane while it ran the real suite, CPU read 0.30 cores, then
# 1.01, then dipped to 0.05 (an I/O lull between test phases) — a single poll of a genuinely
# working pane can fall under the threshold. "Busy on THIS poll" is therefore as wrong for CPU as
# "changed on THIS poll" was for the tail. A positive reading instead marks the pane alive for
# _PROC_LIVENESS_S, which rides over the lulls. The net is NOT weakened: a dead pane never scores a
# single positive reading, so the window never opens and the idle timeout still fires (a dead pane
# dies at ~idle_timeout + this window ≈ 5.75 min, well inside the goal's ~15 min bound).
_PROC_LIVENESS_S = 45.0
#: How often the run log may re-state that the process signal is holding a turn open (seconds).
_PROC_EXTEND_NOTE_S = 300.0
# CLI-STATUS LIVENESS (card §9) — the THIRD signal, and the only one that sees the two cases the
# other two are structurally blind to: pure API-side THINKING (model reasoning server-side: zero
# local CPU, frozen screen except one counter — the codex >25 min pause) and work in DETACHED
# CHILDREN (not descendants of the pane shell, so ProcActivity never samples them — the TTS-2
# auditor). Every one of these CLIs SELF-REPORTS work in its status line; parsing it per-CLI
# (:func:`observatory.holo_terminal.status_busy_token`) turns that report into liveness.
# WINDOWED like the other two, for the same reason: claude repaints its meter about once a second
# but a poll can land between repaints, so "the token changed on THIS poll" would read a working
# pane as frozen. A pane whose counter NEVER moves never opens the window at all, so a hung render
# still dies on exactly today's schedule — the net is not weakened.
_STATUS_LIVENESS_S = 45.0
# MID-TURN POP-UP HOLD — LIVENESS FIRST (run 2026-11-22_0002, 06:54). The mid-turn monitor used to
# stop a run on any unknown pop-up it read twice, 3 s apart (CREW_POLL_S). A codex auditor running
# its lock tests read that way: the run stopped as an ENGINE ERROR while the auditor carried on and
# filed its verdict minutes later, with no key pressed. A pane that shows any of the three signals
# above is working, not waiting for a key, so the hold now waits until all three are quiet — a real
# pop-up freezes the pane, so it is still caught, about _TAIL_LIVENESS_S after it was drawn. A
# pop-up that stays on screen this long is held even while the SCREEN signals say the pane is
# working (a clock ticking behind a modal must not hide it for good). A busy PROCESS TREE waits
# much longer — no clock fakes it, and a working pane must not be stopped (audit of 774f615) — but
# not for ever: a role can leave a dev server or a watcher burning CPU behind a real pop-up
# (re-audit of 2d65471), so after _POPUP_PROC_HOLD_S the pop-up is held even then. While it waits
# on the tree, the run log names it once.
_POPUP_BUSY_HOLD_S = 300.0
_POPUP_PROC_HOLD_S = 1800.0
#: How many times ONE turn may be stopped by a ``dismiss`` pop-up (the codex content filter's
#: rewrite menu, which ends the reply it stops) before the run stops as an ENGINE ERROR. Each time
#: the train closes it with Esc and tells the role to carry on; a third stop in the same turn is a
#: loop that Esc will not end, and the operator decides.
_DISMISS_PER_TURN = 2
#: Catalogue ids that the mid-turn monitor may answer on an idle pane without ending the turn
#: (codex draws ``codex-rate-limit-model-switch`` when a turn ends; choosing row 2 starts nothing).
#: Scoped to explicit entries so unrelated ``DECLINE_UPSELL`` pop-ups keep their existing behavior.
_MIDTURN_ANSWER_IDS = frozenset({"codex-rate-limit-model-switch",
                                 # Claude's session-limit panel: answered by the catalogue ("Stop
                                 # and wait for limit to reset", cursor verified) — then its
                                 # banner's reset time drives the QUOTA WAIT (card send-gate-
                                 # finish-the-train-s-own-send)
                                 "claude-limit-panel",
                                 # antigravity's rating survey drawn in place of its input box
                                 # after its quota banner: answered "Skip" (key 0) — then the
                                 # banner drives the QUOTA WAIT (train run 2026-12-16_0001)
                                 "antigravity-cli-survey-over-footer"})


seat_model_label = panes.seat_model_label
rate_limit_popup_log_line = panes.rate_limit_popup_log_line


def _tail_fingerprint(tail: str) -> str:
    """Stable id of a pane tail's last ~20 lines, whitespace-normalized (CLI-agnostic liveness).

    Mirrors ``loop_engine/supervisor.py::screen_fingerprint`` (last ``_TAIL_WINDOW_LINES`` lines,
    trimmed, sha1) but also collapses internal whitespace RUNS to single spaces so a spinner that
    only changes its indentation/padding still counts as a change while cosmetic re-renders of the
    identical content don't churn the id. A CHANGED fingerprint between polls = the pane is alive.
    Empty / unreadable tail → ``""`` (an absent read path degrades to today's behavior)."""
    if not tail:
        return ""
    lines = tail.splitlines()[-_TAIL_WINDOW_LINES:]
    norm = "\n".join(" ".join(ln.split()) for ln in lines).strip()
    return hashlib.sha1(norm.encode("utf-8", "replace")).hexdigest()

# The train's ONE fixed pipeline order + which roles GATE it (emit a DECISION verdict).
ORDER = ("CO", "AU", "SU")
GATE_ROLES = frozenset({"AU", "SU"})
#: The lowercased log tokens whose lines may carry a verdict (auditor + supervisor gate).
VERDICT_ROLES = frozenset({"auditor", "supervisor"})
REWORK_ROUTE = "routing back to coder (rework #"   # how the log marks a round back to the coder
_CO_INDEX = ORDER.index("CO")

# Run lifecycle states the loop reports (distinct from the board's card statuses).
DEPARTING = "departing"
RUNNING = "running"
SHIPPED = "shipped"
BLOCKED = "blocked"
ABORTED = "aborted"
HELD = runs.HELD          # waiting for an OPERATOR RULING — the driver, its lock and the panes live on

_MERGE_HASH_RE = re.compile(r"(?:pushed|merge[d_]?[\s:=]*(?:hash[\s:=]*)?)\s*([0-9a-f]{7,40})",
                            re.IGNORECASE)

# T4a.1 — turn-prompt DELIVERY hardening (live lesson, run 2026-07-06_0001): a prompt typed
# into a GENERATING / stop-hooked claude pane can vanish with ZERO echo — the post-overrule
# resume prompt never reached the coder and the run stalled on the coder's honest "waiting".
# Fix: (1) wait for the target pane to SETTLE before typing + a small extra quiet gap
# (stop hooks keep eating input past visual idle); (2) if the pane then never goes active
# AND never files an entry, re-send the prompt ONCE.
_NUDGE_SETTLE_MAX_S = 90.0    # max wait for the pane to settle before typing anyway
_NUDGE_EXTRA_SETTLE_S = 10.0  # extra quiet gap after settle (10-30s observed for stop-hook settling)
_DELIVERY_RENUDGE_S = 120.0   # idle + entry-less this long after the prompt → resend once


#: The label of a run the ENGINE stopped (a pop-up refusal: the train could not drive a pane) —
#: on the card, the run log and /train. Never "HOLD": a HOLD is a role's own request in the log.
ENGINE_ERROR_LABEL = "ENGINE ERROR (needs a code fix)"
#: The label of a run held because a message the train typed was NOT DELIVERED: its text is still
#: in the pane's input box (card 2026-11-28). Its own hold reason, worded as such.
NOT_DELIVERED_LABEL = "NOT DELIVERED"
#: The label of a run held because a seat's CLI showed a USED-UP quota (card send-gate-finish-the-
#: train-s-own-send): a WAIT the train ends by itself at the reset time, never an ENGINE ERROR —
#: ``WAITING FOR QUOTA: codex on the AU pane, usage limit, resets at 19:35``.
QUOTA_WAIT_LABEL = "WAITING FOR QUOTA"


class _RulingFiled(Exception):
    """An operator ruling arrived while the train was about to press its own Enter: the ruling
    wins — no Enter (raised from the one-shot's claim, so nothing is written)."""


@dataclass
class OperatorHold:
    """A HOLD the run is about to wait on: what the operator must decide, and for whom.

    ``grant`` is the log index rulings count FROM (the blocker entry for an SU HOLD — T4a.2's
    rule, so a ruling the operator wrote before the engine even noticed the HOLD still counts);
    ``index`` is the HOLD (or operator QUESTION) entry itself; ``to`` the role (``CO`` | ``SU``)
    the ruling goes to VERBATIM; ``source`` ``"adjudication"``, ``"question"``, ``"popup"`` (an
    ENGINE ERROR) or ``"not_delivered"`` (a message still in the pane's box). ``what``: the pop-up
    log's WHAT for a pop-up / delivery hold."""
    question: str
    to: str = "CO"
    grant: int = -1
    index: int = -1
    source: str = "adjudication"
    what: str = ""
    #: the pane the hold is about and the capture that stopped it — carried with the hold, since a
    #: pane spawned mid-run that met a pop-up at its boot is not in the driver (audit rework #1)
    pane: str = ""
    screen: str = ""
    #: the train's OWN send the hold may FINISH BY ITSELF (card send-gate-finish-the-train-s-own-
    #: send): ``{"cause": "unread"|"own-text", "text", "kind", "runtime", "why"}`` — its line is
    #: typed and only its Enter was refused — or ``{"cause": "resume", "why"}``: the screen could
    #: not be read before anything was typed. ``None``: only a ruling ends the hold.
    finish: Optional[dict] = None
    #: a USED-UP quota on the seat's pane (:class:`conveyor_engine.quota.Quota`): the hold is a
    #: QUOTA WAIT, which the train ends by itself at the reset time
    quota: Optional[object] = None


def _what_of(rec: dict) -> str:
    """The pop-up log's WHAT for a refusal's ``popup`` record."""
    rec = rec or {}
    if rec.get("state") == "known":
        return str(rec.get("id") or "")
    if rec.get("own_text"):
        return "own-text-not-recognised"
    if rec.get("state") == "unreadable":
        return "read-failed"
    return "unknown"


@dataclass
class RunContext:
    """Everything the loop + briefings need about a departure (the run's single truth)."""
    run_id: str
    run_dir: str
    workspace: str
    branch: str = ""
    base: str = ""
    repo_root: str = ""
    card_slug: str = ""
    lane: int = 1          # 🛤 the rail-yard lane this run rides (pane badges "Train <lane> CO")


def extract_merge_hash(text: str) -> str:
    """The commit hash the SUPERVISOR reports it pushed (toggle ON), or ``""``.

    The engine NEVER runs git — merge + push are SU's job (kept separable); this only RECORDS
    what SU wrote in its verdict/merge line (``merge: pushed <hash>`` in the template). Returns
    the first 7–40 hex token after ``pushed``/``merge``, else empty."""
    m = _MERGE_HASH_RE.search(text or "")
    return m.group(1) if m else ""


# ------------------------------------------------------------------------- the driver
class LiveDriver:
    """Sends turn prompts + checks pane liveness over a real transport (COPY-adapt of drive).

    Wraps a :class:`conveyor_engine.panes.LiveTransport` (or any transport) + the role→handle
    map from :func:`conveyor_engine.panes.depart_panes`. The loop only ever calls ``nudge`` /
    ``pane_exists`` / ``pane_id``, so tests swap this for a scripted fake with no panes."""

    def __init__(self, transport, handles: dict) -> None:
        self.transport = transport
        self.handles = {r: h for r, h in (handles or {}).items() if h is not None}
        # PROCESS-TREE LIVENESS: the sampler keeps the previous CPU reading per pid, so ONE
        # instance must live for the whole run (like the sensor's PaneState).
        self._proc = sensing.ProcActivity()
        self._pids: dict[str, Optional[int]] = {}    # session_id -> pane shell pid (resolved once)

    def pane_id(self, role: str) -> str:
        h = self.handles.get(role)
        return h.session_id if h is not None else ""

    def pane_pid(self, role: str) -> Optional[int]:
        """The pane's shell pid from ptyd — resolved ONCE per session and cached.

        A session's pid never changes, so this asks ptyd exactly once per pane (NOT once per
        poll): the goal's "do not poll ptyd harder than the existing cadence" is why the busy
        signal itself reads ``/proc`` directly and never the daemon. Keyed by session id (not
        role) so a lazily re-spawned pane can never inherit a dead pane's pid. A transient ptyd
        hiccup is NOT cached — it retries on the next poll and degrades to no signal meanwhile."""
        sid = self.pane_id(role)
        if not sid:
            return None
        if sid not in self._pids:
            try:
                pid = (ptyd_client.get_session(sid) or {}).get("pid")
            except Exception:  # noqa: BLE001 — a ptyd hiccup must not kill a live turn
                return None
            self._pids[sid] = int(pid) if pid else None
        return self._pids[sid]

    def pane_busy(self, role: str) -> Optional[bool]:
        """True iff the pane's PROCESS TREE is burning CPU — the signal a static screen can't fake.

        ``None`` = no reading (no pane / unreadable / first sample, which only baselines) ⇒ the
        loop falls back to the screen signals. Sampled on the REAL clock (``monotonic``), never the
        loop's injectable one: a CPU *rate* is only meaningful against wall time."""
        return self._proc.busy(self.pane_pid(role), time.monotonic())

    def busy_note(self, role: str) -> str:
        """The last busy reading in words, for the run-log evidence line ('0.97 cores across 6 procs')."""
        return self._proc.note(self._pids.get(self.pane_id(role)))

    def pane_exists(self, role: str) -> bool:
        sid = self.pane_id(role)
        if not sid:
            return False
        try:
            live = {p.get("pane_id") for p in holo_terminal.list_panes()}
        except Exception:  # noqa: BLE001 — a listing hiccup should not kill a live turn
            return True
        return sid in live

    def nudge(self, role: str, text: str) -> dict:  # TRAIN-MODULE: live turn nudge — see /train + docs/archive/CREW_TRAIN_PLAN.md
        h = self.handles.get(role)
        if h is None:
            return {"ok": False, "error": f"no pane for {role}"}
        return self.transport.send(h, text, kind="turn")

    def finish_send(self, pane_id: str, *, text: Optional[str] = None, runtime: str = "",
                    kind: str = "message", stamp: Optional[dict] = None,
                    on_commit=None, on_uncommit=None) -> dict:  # TRAIN-MODULE: finish the train's own send (one Enter)
        """Press Enter ONCE on the train's own line left in ``pane_id``'s box — the ONE shared
        helper every engine uses (:func:`observatory.actions.finish_own_send`): only on a screen
        that reads, shows no pop-up, and whose box — and ptyd's pending line — hold exactly that
        text. ``on_commit`` / ``on_uncommit``: the train persists its one-shot claim right before
        the write (and gives it back only on a write proven to have written nothing)."""
        from observatory import actions
        try:
            return actions.finish_own_send(pane_id, text=text, runtime=runtime, kind=kind,
                                           stamp=stamp, by="the train", on_commit=on_commit,
                                           on_uncommit=on_uncommit)
        except Exception as exc:  # noqa: BLE001 — a failed look presses nothing; the hold stays
            return {"pressed": False, "delivered": False, "state": "unread", "why": repr(exc),
                    "line": f"not pressed: {exc!r}"}

    def pane_ready(self, pane_id: str, runtime: str = "") -> tuple:  # TRAIN-MODULE: is the box ready for the train's line?
        """``(ready, why, view)`` — READ-ONLY, the shared check every engine uses
        (:func:`observatory.actions.pane_ready`): the screen reads, no pop-up shows (``view``: the
        one that does) and the live input box (or floating composer) is EMPTY."""
        from observatory import actions
        try:
            return actions.pane_ready(pane_id, runtime)
        except Exception as exc:  # noqa: BLE001
            return False, repr(exc), None

    def dismiss_popup(self, role: str, view) -> dict:  # TRAIN-MODULE: mid-turn dismiss (Esc) of a catalogued pop-up
        """Press the ONE key that answers the ``dismiss`` pop-up ``view`` (Esc) on ``role``'s pane,
        through the send funnel, DECLARING the pop-up it answers. The funnel reads the screen again
        and lets the key through only while that pop-up is still the live screen
        (:func:`common.popups.automated_send_refusal`)."""
        h = self.handles.get(role)
        if h is None:
            return {"ok": False, "error": f"no pane for {role}"}
        try:
            return panes._press_popup_key(h.session_id, "escape", view)
        except Exception as exc:  # noqa: BLE001 — a keystroke hiccup is reported, never fatal
            return {"ok": False, "error": repr(exc)}

    def answer_popup(self, role: str, view) -> dict:  # TRAIN-MODULE: mid-turn answer of a catalogued rate-limit pop-up
        """Answer ONLY the observed catalogue pop-up ``view`` on ``role``'s pane via
        :func:`panes._answer_popups`, reading the screen fresh (never reusing a stale capture) and
        pressing only through the send funnel declaring ``view.id``. If the fresh screen shows a
        different pop-up (e.g. content filter), zero keys are sent and control returns to the loop."""
        h = self.handles.get(role)
        if h is None:
            return {"ok": False, "error": f"no pane for {role}"}
        only_id = getattr(view, "id", "") or ""
        if not only_id:
            return {"ok": False, "error": "no pop-up id specified"}
        try:
            res = panes._answer_popups(h.session_id, runtime=h.runtime, ready=lambda _s: True,
                                       only_id=only_id)
        except Exception as exc:  # noqa: BLE001 — a keystroke hiccup is reported, never fatal
            return {"ok": False, "error": repr(exc)}
        if res.blocked is not None:
            if res.blocked.id != only_id:
                return {"ok": True, "answered": list(res.answered), "screen": res.screen,
                        "pre_screen": res.pre_screen, "replaced": True}
            return {"ok": False, "answered": list(res.answered), "screen": res.screen,
                    "pre_screen": res.pre_screen,
                    "error": res.reason or f"{res.blocked.describe()} is showing"}
        if not res.ok:
            return {"ok": False, "answered": list(res.answered), "screen": res.screen,
                    "pre_screen": res.pre_screen,
                    "error": res.reason or "the pop-up is still on screen"}
        return {"ok": True, "answered": list(res.answered), "screen": res.screen,
                "pre_screen": res.pre_screen}

    def screen(self, role: str) -> str:
        """The pane's WHOLE visible screen — for the mid-turn pop-up monitor, which must see a menu
        wherever the CLI draws it (OpenCode centres its dialogs ~150 rows up a 300-row pane, far
        above the 20-row :meth:`tail`). ``""`` on any hiccup / no pane."""
        sid = self.pane_id(role)
        if not sid:
            return ""
        try:
            return holo_terminal.capture(sid) or ""
        except Exception:  # noqa: BLE001 — a capture hiccup must not kill a live turn
            return ""

    def tail(self, role: str) -> str:
        """The pane's rendered visible tail (last ~20 lines) for the tail-change activity guard.

        Reads through the same live seam sensing uses (``holo_terminal.capture`` on the role's
        pane id). Returns ``""`` on any hiccup / no pane — the guard treats an empty read as "no
        change", so a listing/ptyd blip degrades to today's PaneState-only behavior, never crashes
        a live turn. Test/DryRun drivers simply DON'T define ``tail`` and get the same degrade."""
        sid = self.pane_id(role)
        if not sid:
            return ""
        try:
            return holo_terminal.capture(sid, lines=_TAIL_WINDOW_LINES) or ""
        except Exception:  # noqa: BLE001 — a capture hiccup must not kill a live turn
            return ""


def _dismiss_nudge(view, run_dir, tok: str, is_gate: bool) -> str:
    """The line a role gets after the train closed a ``dismiss`` pop-up mid-turn with Esc
    (:meth:`ConveyorLoop._close_dismiss_popup`, verified gone before this is sent).

    Worded from the operator's own rulings on run 2026-11-22_0002, which brought the codex
    auditor back after each stop: the same chat, the same turn, and work worded as correctness
    checks — the filter stopped replies that read as ways around a safeguard. A gate is told to
    judge with the evidence it has and file a verdict; a coder to carry on and hand off."""
    cmd = role_command(run_dir, tok)
    if is_gate:
        work = ("Carry on from where you stopped, using the evidence you already have. Write "
                "probes and findings as plain correctness checks of the code under review (what "
                "it must do), never as ways around a safeguard. When the turn's work is complete, "
                f"file exactly one verdict: `{cmd} verdict PASS|NEEDS_FIX|FAIL \"reason\"`.")
    else:
        work = ("Carry on with your work from where you stopped. Word commands, tests and notes "
                "as plain correctness checks of what the code must do, never as ways around a "
                "safeguard. When the turn's work is complete, finish it with "
                f"`{cmd} done \"summary\"`.")
    return (f"Your last reply was stopped by the CLI's content filter, which offered a menu of "
            f"rewrites that would each start a new chat ({view.id}). The train closed it with "
            f"Esc: no rewrite was chosen, nothing was sent, and this is still the same chat and "
            f"the same turn. {work}{long_text_hint()}")


# --------------------------------------------------------------------------- the loop
class ConveyorLoop:
    """Drive one departed card through ``CO → AU ⇄ CO → SU`` to SHIPPED or terminal ⛔."""

    def __init__(self, *, card: dict, ctx: RunContext, driver,
                 sensor=None, clock: Callable[[], float] = time.time,
                 sleep: Callable = time.sleep, merge_enabled: bool = False,
                 abort_check: Optional[Callable[[], bool]] = None,
                 abort_reason: Optional[Callable[[], str]] = None,
                 on_event: Optional[Callable] = None,
                 transport=None, pane_handles: Optional[dict] = None,
                 initial_hold=None) -> None:
        self.card = card
        self.slug = card.get("slug", "")
        self.ctx = ctx
        self.driver = driver
        self.sensor = sensor or sensing.ConveyorSensor()
        self.clock = clock
        self.sleep = sleep
        self.merge_enabled = merge_enabled
        self.abort_check = abort_check or (lambda: False)
        # T4-STOP: the verdict a ⏹ STOP abort mirrors onto the card. departure wires this to
        # read the ``.stop`` marker so the loop's block text MATCHES the endpoint's (no clobber).
        self.abort_reason = abort_reason or (lambda: "aborted by operator")
        self.on_event = on_event
        # T4b: the departure's transport + role→PaneHandle map, ONLY used at the terminal
        # SHIPPED step to auto-close panes (gated by settings; None/empty ⇒ never attempted).
        self.transport = transport
        self.pane_handles = pane_handles or {}
        self.status = DEPARTING
        self.rework = 0                       # NEEDS_FIX ⇄ CO cycles seen this run
        self.overruled = False                # T4a: an SU overrule already spent this run
        self._consumed = set()                # T4a.4: verdict entry indexes already routed on
        # A ruling carried VERBATIM into a role's next turn prompt: the SU's overrule (→ CO), an
        # operator's ruling after a HOLD (→ the role the HOLD named). Consumed by that turn.
        self._notes: dict = {}
        # The first turn after a HOLD counts the target's entries FROM the ruling (T4a.2's rule
        # for rulings): a role that read the ruling in the log and acted before its prompt landed
        # is seen at once, instead of being asked to redo it. Consumed by that turn.
        self._grant_floor: dict = {}
        # RESUME: the log index the resume started at. A pane re-spawned after it must post a
        # fresh join (None on a normal departure — "has it ever joined" is the whole rule there).
        self._rejoin_after: Optional[int] = None
        # Roles whose SPAWN BOOTSTRAP carried their first turn — _run_turn consumes the flag and
        # skips the separate first turn prompt (it used to land mid-work). Seeded from the handles
        # we are CONSTRUCTED with: a departure-spawned pane (today: CO) was briefed with the same
        # turn-carrying bootstrap as a lazy-spawned one, so it owes no second prompt either. The
        # lazy-spawn paths below add their roles as they are born.
        self._fresh_spawn = set(self.pane_handles)
        # SECOND CODER: the physical coder SEAT the logical CO step runs in — "CO" until a
        # CODER SWITCH is acted on, "CO2" after (for the rest of the run). ``coder_switch`` is the
        # run.json record once acted on. ``_coder_trigger`` is the log index of the verdict that
        # routed the coming coder step (None for any other route): a switch filed AFTER it leaves
        # that round with coder 1. ``_route_verdict`` is that verdict's text, for CO2's takeover.
        self.coder_seat = "CO"
        self.coder_switch: dict = {}
        self._coder_trigger: Optional[int] = None
        self._route_verdict = ""
        # POP-UP GUARD: a pane spawned mid-run whose boot met a pop-up the train may not answer —
        # kept (not re-spawned) so that, once the operator has answered it by hand and ruled, the
        # SAME pane is re-gated and briefed (seat -> PaneHandle).
        self._unbriefed: dict = {}
        #: a :class:`panes.NotDelivered` the departure met briefing the CO: the run holds on it
        #: first, in :meth:`_wait_aboard` (card 2026-11-28 — never a refused, torn-down departure)
        self._initial_hold = initial_hold
        #: seat -> the index of the last setup step resolved for a pane a NOT DELIVERED stopped
        #: mid-setup: its setup goes on AFTER it. Kept until that pane is briefed, advanced by any
        #: later stop, and PERSISTED (run.json ``setup_checkpoints``) so a resumed run — a new
        #: driver — sets the same pane up from the same point (audit rework #3).
        self._resume_after: dict = {}
        #: an SU adjudication a hold interrupted: ``{"blocker", "prompted", "nudged"}`` — resumed
        #: after the operator's ruling (``prompted``: its prompt was typed, ``nudged``: its
        #: follow-up was — neither is typed again; persisted in run.json for a resumed driver)
        self._pending_adjudication: Optional[dict] = None
        #: the log index of the newest OPERATOR RULING a hold already CONSUMED: a ruling counts
        #: for ONE hold — a later hold (the adjudication's own HOLD, whose rulings count from the
        #: blocker entry) is never released by it again (audit rework #5)
        self._ruling_consumed: int = -1
        # THE POP-UP LOG (card 2026-11-28): every pane this run drives says who it is — a resumed
        # run's panes too — and the WHAT of the pop-up / delivery that stops a step (seat -> what).
        self._stop_what: dict = {}
        self._stop_screen: dict = {}     # seat -> the capture that stopped its step
        self._stop_delivery: dict = {}   # seat -> the NOT DELIVERED verdict that stopped it
        #: seat -> what a hold may FINISH BY ITSELF after a refusal that typed nothing (a screen
        #: read that failed before the first write — card send-gate-finish-the-train-s-own-send)
        self._stop_finish: dict = {}
        #: steps whose turn message the hold FINISHED (one Enter, DELIVERED): their next turn is
        #: not typed again — the role is already on it
        self._finished_turn: set = set()
        #: steps whose hold was RULED while the train's own Enter was already going in (audit
        #: rework #9): the role has the turn message but never saw the ruling — it gets the ruling
        #: as its OWN message, and nothing it filed before that counts as acting on it
        self._late_ruling: set = set()
        #: step -> the run-log index at the instant a resumed run's leftover turn line got its
        #: Enter (``_finish_on_resume``): that turn's entries count from there (audit rework #12)
        self._resume_submitted: dict = {}
        #: seat -> the used-up banner a QUOTA WAIT already waited out, ``(line, count on screen)``
        #: — the same banner, still on screen after the run went on, never starts a second wait
        self._quota_waited: dict = {}
        #: seat -> consecutive QUOTA WAITs with no reset time on screen (the back-off step)
        self._quota_attempts: dict = {}
        #: role -> the screen the turn loop's pop-up read just took (the quota check reuses it)
        self._poll_screen: dict = {}
        #: a RESUMED run's outstanding self-finish (the last driver's hold record, run.json): its
        #: step, cause, text, kind, CLI, pane and whether its one Enter was already pressed
        self._pending_finish: Optional[dict] = None
        self._restore_setup_checkpoints()
        for seat, h in self.pane_handles.items():
            panes.bind_pane(h, seat, ctx.run_id)

    # ---- helpers ------------------------------------------------------------
    def _log(self):
        return runs.log_path(self.ctx.run_id)

    def _audit(self, text: str) -> None:
        runs.append_log(self.ctx.run_id, "conveyor", "system", text)
        if self.on_event:
            self.on_event(text)

    # ---- SECOND CODER: the coder seat -------------------------------------------
    def _seat(self, role: str) -> str:
        """The pane SEAT a pipeline step runs in: the coder step is ``CO2``'s after a switch."""
        return self.coder_seat if role == "CO" else role

    def _has_co2(self) -> bool:
        entry = (self.card.get("loadout") or {}).get("CO2")
        return isinstance(entry, dict) and bool(entry.get("agent"))

    def _muted_roles(self) -> frozenset:
        """Log tokens whose entries route NOTHING: coder 1's, once the run switched coder."""
        return frozenset({runs.ROLE_TOKEN["CO"]}) if self.coder_seat == "CO2" else frozenset()

    def _sync_coder_switch(self, trigger: Optional[int] = None) -> None:
        """Move the coder seat to CO2 if the run has switched coder (read from the LOG — durable).

        Called at the top of every coder step and when a run resumes. A switch the engine already
        acted on (run.json ``coder_switch``, e.g. before a stop + resume) just restores the seat.
        Otherwise the first ``CODER SWITCH`` entry from the auditor or the operator counts — unless
        it was filed AFTER ``trigger`` (the verdict that routes this coder step): then this round
        stays with coder 1 and the switch takes effect at the next coder step. Failing that, a gate
        sending the work back more than the card's limit (:meth:`_auto_coder_switch`) switches by itself.
        A run whose card sets no CO2 never switches (the bin and the operator route refuse it; a
        hand-typed line is ignored). On the first detection: audit, record, stop coder 1's pane."""
        if self.coder_seat == "CO2" or not self._has_co2():
            return
        rec = runs.get_coder_switch(self.ctx.run_id)
        if rec:
            self.coder_seat, self.coder_switch = "CO2", rec
            self._retire_coder1(stop=False)
            return
        sw = sensing.scan_coder_switch(self._log())
        if sw is None or (trigger is not None and sw["index"] > trigger):
            sw = self._auto_coder_switch(trigger)
            if sw is None:
                return
        self.coder_seat = "CO2"
        self.coder_switch = {"index": sw["index"], "by": sw["role"], "reason": sw["reason"],
                             "at": runs._now_iso()}
        runs.set_coder_switch(self.ctx.run_id, self.coder_switch)
        self._audit(f"coder switch: CO → CO2 — {sw['reason']}")
        self._retire_coder1(stop=True)

    def _auto_coder_switch(self, trigger: Optional[int]) -> Optional[dict]:
        """The switch nobody filed: this verdict sends the work back past the card's own limit, or
        the Settings one when the card sets none.

        Counted from the log as well as ``self.rework``, which starts again at 0 when a run resumes."""
        if trigger is None:                   # a ruling, a question: not a round back
            return None
        rounds = max(self.rework, self._log().read_text(encoding="utf-8", errors="replace").count(REWORK_ROUTE))
        limit = self.card.get("coder_switch_after") or _settings.coder_switch_after()
        if rounds <= limit:
            return None
        return {"index": trigger, "role": "conveyor",
                "reason": f"automatic: a gate sent the work back {rounds} times, the limit is {limit}"}

    def _retire_coder1(self, *, stop: bool) -> None:
        """Take coder 1 out of the run: drop its handle so nothing can prompt it again and, on the
        switch itself, ESC-stop its pane the way ⏹ STOP does (the pane stays alive for reading;
        run.json keeps its id, so the autoclose sweep closes it with the rest)."""
        handle = self.pane_handles.pop("CO", None)
        if hasattr(self.driver, "handles"):
            self.driver.handles.pop("CO", None)
        self._fresh_spawn.discard("CO")
        if not stop:
            return
        sid = handle.session_id if handle is not None else runs.get_panes(self.ctx.run_id).get("CO")
        if not sid:
            self._audit("coder switch: coder 1 has no recorded pane — nothing to stop")
            return
        if self.transport is None:
            self._audit(f"coder switch: no transport — coder 1's pane ({sid}) was not stopped")
            return
        try:
            panes.stop_run_panes({"CO": sid}, self.transport, message=panes.CODER_SWITCH_MESSAGE,
                                 audit=self._audit, roles=("CO",), card=self.card)
        except Exception as exc:  # noqa: BLE001 — a failed ESC must not kill the run; coder 1 is
            self._audit(f"coder switch: could not stop coder 1's pane ({sid}) — {exc}")  # muted anyway

    def _takeover_text(self) -> str:
        """CO2's takeover note: the switch reason + the verdict that routed this coder step."""
        verdict = self._route_verdict
        if not verdict:
            v = sensing.newest_verdict_after(self._log(), VERDICT_ROLES, -1)
            verdict = v["text"] if v and v["kind"] in ("NEEDS_FIX", "FAIL") else ""
        return briefings.takeover_note(self.coder_switch.get("reason", ""), verdict, self.ctx)

    def _card_status(self) -> str:
        card = train_store.read_card(self.slug)
        return card.get("status", "") if card else ""

    def _tail_fp(self, role: str) -> Optional[str]:
        """Fingerprint of ``role``'s pane tail via the driver's ``tail`` seam, or ``None``.

        ``None`` = this driver has NO read path (DryRun / scripted test drivers) → the caller
        must fall back to today's PaneState-only behavior. A driver WITH ``tail`` that returns an
        empty/unreadable tail yields ``_tail_fingerprint("") == ""`` — a real, comparable value
        (an empty screen is a valid state), so a momentary blank never reads as "went active"."""
        reader = getattr(self.driver, "tail", None)
        if reader is None:
            return None
        try:
            return _tail_fingerprint(reader(role) or "")
        except Exception:  # noqa: BLE001 — a tail-read hiccup degrades to PaneState-only, never fatal
            return None

    def _read_pane(self, pane_id: str) -> str:
        """``pane_id``'s visible screen through the transport (``""`` if it has no reader): the
        hold of a pane no seat owns yet — a setup pane — saves its screen too (audit rework #9)."""
        reader = getattr(self.transport, "screen_of", None)
        if not pane_id or reader is None:
            return ""
        try:
            return reader(pane_id) or ""
        except Exception:  # noqa: BLE001 — a read hiccup is non-fatal
            return ""

    def _read_screen(self, role: str) -> str:
        """Read ``role``'s visible screen through the driver's ``screen`` / ``tail`` seam (``""`` if none)."""
        reader = getattr(self.driver, "screen", None) or getattr(self.driver, "tail", None)
        if reader is None:
            return ""
        try:
            return reader(role) or ""
        except Exception:  # noqa: BLE001 — a read hiccup is non-fatal
            return ""

    def _seat_model_label(self, role: str) -> str:
        """The loadout model (and non-auto effort) configured for ``role``, for log lines."""
        return seat_model_label(self.card, role)

    def _audit_answered_popups(self, role: str, answered, screen: str = "",
                               pre_screen: str = "") -> None:
        """Record a run-log note when the train answered a quota-warning pop-up on ``role``'s pane."""
        if "codex-rate-limit-model-switch" not in (answered or ()):
            return
        fallback = "" if popups.weekly_limit_notice(screen) else self._read_screen(role)
        line = rate_limit_popup_log_line(role, self.card, answered, screen, fallback,
                                         pre_screen=pre_screen)
        if line:
            self._audit(line)

    def _nudge(self, role: str, text: str) -> dict:
        """Send a turn/nudge line via ``driver.nudge`` and audit any rate-limit pop-up the send gate answered."""
        r = self.driver.nudge(role, text)
        if isinstance(r, dict) and r.get("popups_answered"):
            self._audit_answered_popups(role, r.get("popups_answered"),
                                        str(r.get("popup_screen") or ""),
                                        pre_screen=str(r.get("popup_pre_screen") or ""))
        return r

    def _blocking_popup(self, role: str):
        """The pop-up on ``role``'s pane that stops its turn, or ``None``.

        Read through the driver's ``screen`` seam (the WHOLE visible screen — a centred OpenCode
        dialog sits far above the activity guard's 20-row ``tail``, which is the fallback for a
        driver without ``screen``; a driver with neither has no screen, so no opinion). Blocking = a
        pop-up the catalogue does not know, or the codex update menu (pre-flight only) — both for
        the OPERATOR — a ``dismiss`` pop-up (the codex content filter's rewrite menu, closed with
        Esc), or an explicitly mid-turn-answerable entry (:data:`_MIDTURN_ANSWER_IDS`: codex's
        "Approaching rate limits" menu drawn when a turn ends, answered by text to its safe row
        once liveness is quiet). Other catalogued pop-ups stay with the send gate; a picker is a
        menu the train itself opened."""
        reader = getattr(self.driver, "screen", None) or getattr(self.driver, "tail", None)
        if reader is None:
            return None
        try:
            screen = reader(role) or ""
        except Exception:  # noqa: BLE001 — a read hiccup is no pop-up; the next poll looks again
            return None
        agent = str(((self.card.get("loadout") or {}).get(role) or {}).get("agent") or "")
        self._poll_screen[role] = screen
        self._note_input_seen(role, screen)
        view = popups.detect(screen, agent)
        if view.draft:
            view = self._own_view(role, view, screen)
        # THE POP-UP LOG: every read is a sighting — a pop-up (blocking or not, known or not, the
        # train's own text it no longer owns), a clear screen (closes the last one) or a read
        # that failed (audit rework #1).
        try:
            popup_log.sighting(self.driver.pane_id(role), view, screen,
                               read_ok=bool(str(screen).strip()))
        except Exception:  # noqa: BLE001 — a log line is never worth a failed turn
            pass
        if not view.showing:
            return None          # no pop-up, or the train's OWN unsubmitted typing
        if view.state == "unknown" or (
            view.state == "known"
            and (view.entry.kind in (popups.UPDATE_PREFLIGHT_ONLY, popups.DISMISS)
                 or view.id in _MIDTURN_ANSWER_IDS)
        ):
            self._last_popup_screen = screen
            self._stop_what[role] = view.what
            self._stop_screen[role] = screen
            return view
        return None

    def _popup_log(self, role: str, what: str, decision: str, reason: str = "", *,
                   screen: Optional[str] = None, key: str = "", dedupe: bool = True,
                   save: Optional[bool] = None, pane: str = "") -> None:
        """One pop-up log line for ``role``'s pane (or ``pane``) — deduped: an unchanged pop-up is
        logged once."""
        try:
            popup_log.record(pane or self.driver.pane_id(role), what=what or "unknown",
                             decision=decision, reason=reason, screen=screen, key=key,
                             dedupe=dedupe, save=save)
        except Exception:  # noqa: BLE001 — a log line is never worth a failed turn
            pass

    def _answer_midturn_popup(self, role: str, view, *, pre_screen: str = "") -> tuple:
        """Answer a ``decline-upsell`` pop-up ``view`` mid-turn through ``driver.answer_popup``,
        then verify the menu is gone. ``(ok, answered_ids, screen, pre_screen, why)``."""
        ans = getattr(self.driver, "answer_popup", None)
        if ans is None:
            return (False, [], "", "", "this driver cannot answer a pop-up")
        try:
            r = ans(role, view)
        except Exception as exc:  # noqa: BLE001 — reported in the run log, never fatal
            return (False, [], "", "", repr(exc))
        r_pre = str(r.get("pre_screen") or "") if isinstance(r, dict) else ""
        ans_pre = r_pre if popups.weekly_limit_notice(r_pre) else (pre_screen or r_pre)
        if isinstance(r, dict) and r.get("ok") is False:
            return (False, list(r.get("answered") or ()), str(r.get("screen") or ""), ans_pre,
                    str(r.get("error") or "the pop-up was not answered"))
        answered = list(r.get("answered") or ()) if isinstance(r, dict) else [view.id]
        screen = str(r.get("screen") or "") if isinstance(r, dict) else ""
        after = self._blocking_popup(role)
        if after is not None and after.id == view.id:
            after_screen = getattr(self, "_last_popup_screen", "")
            keep_pre = after_screen if popups.weekly_limit_notice(after_screen) else ans_pre
            return (False, answered, screen, keep_pre, "the pop-up is still on screen")
        return (True, answered, screen, ans_pre, "")

    def _close_dismiss_popup(self, role: str, view) -> tuple:
        """Press Esc on the ``dismiss`` pop-up ``view`` through the driver's ``dismiss_popup`` seam,
        then look until it is gone. ``(closed, why)``: ``closed`` only when the key went in AND the
        screen no longer shows that pop-up, so the run log never claims an Esc that did not happen
        (audit of 774f615). A driver without the seam cannot press a key: never closed."""
        press = getattr(self.driver, "dismiss_popup", None)
        if press is None:
            return (False, "this driver cannot press a key")
        try:
            r = press(role, view)
        except Exception as exc:  # noqa: BLE001 — reported in the run log, never fatal
            return (False, repr(exc))
        if isinstance(r, dict) and r.get("ok") is False:
            return (False, str(r.get("error") or "the key was not sent"))
        for _look in range(2):
            self.sleep(popups.SETTLE_S)
            after = self._blocking_popup(role)
            if after is None or after.id != view.id:
                return (True, "")     # the funnel logged "answered: Esc" when the key landed
        return (False, "Esc went in but the menu is still on screen")

    def _note_input_seen(self, role: str, screen: str) -> None:
        """Tell the funnel what this read saw: a READY live input box on ``role``'s pane ends the
        machine's ownership of what it typed there before (audit rework #7). The line that says so
        names this reader: the turn loop's poll of that seat."""
        try:
            from observatory import actions
            actions.note_input_seen(self.driver.pane_id(role), screen,
                                    by=f"the turn loop's poll ({runs.ROLE_TOKEN.get(role, role)})")
        except Exception:  # noqa: BLE001 — a missed observation only keeps ownership stricter
            pass

    def _own_view(self, role: str, view, screen: str):
        """``view`` (a box holding text) as the guard must treat it: no pop-up when the funnel's
        record owns it; else still unknown, but — when the box holds the train's own typed text
        that the record no longer counts — saying so (card 2026-11-28), never "a pop-up"."""
        try:
            from observatory import actions
            owned, why, mine = actions.draft_ownership(self.driver.pane_id(role), view, screen)
        except Exception:  # noqa: BLE001 — no record, no excuse
            return view
        if owned:
            return popups.View()
        try:
            actions._log_not_owned(self.driver.pane_id(role), why)
        except Exception:  # noqa: BLE001
            pass
        if mine:
            import dataclasses
            return dataclasses.replace(view, own_text=why)
        return view

    def _proc_busy(self, role: str) -> bool:
        """True iff the driver's ``pane_busy`` seam says this role's PROCESS TREE is working.

        The second liveness signal, and the only one a static screen cannot fake (run
        2026-07-13_0002). Same optional-seam contract as :meth:`_tail_fp`: a driver WITHOUT
        ``pane_busy`` (DryRun / scripted test drivers) or an unreadable/first (baseline-only)
        sample yields ``None`` → ``False`` here, i.e. NO rescue and today's screen-only behavior.
        Only a positive reading ever extends a turn, so the signal can save a working pane but can
        never keep a dead one alive."""
        reader = getattr(self.driver, "pane_busy", None)
        if reader is None:
            return False
        try:
            return reader(role) is True
        except Exception:  # noqa: BLE001 — a /proc or ptyd hiccup degrades to screen-only, never fatal
            return False

    def _status_busy(self, pane: str) -> Optional[str]:
        """The pane's CLI-STATUS busy token via the sensor's optional ``status_busy`` seam.

        Same optional-seam contract as :meth:`_tail_fp` / :meth:`_proc_busy`: a sensor WITHOUT
        ``status_busy`` (scripted test sensors) yields ``None`` ⇒ no signal ⇒ today's behavior.
        Only a positive reading ever extends a turn, so this can save a working pane but never
        keep a dead one alive."""
        reader = getattr(self.sensor, "status_busy", None)
        if reader is None:
            return None
        try:
            return reader(pane)
        except Exception:  # noqa: BLE001 — a capture hiccup degrades to screen-only, never fatal
            return None

    def _busy_note(self, role: str) -> str:
        """The driver's human-readable last busy reading (''), for the run-log evidence line."""
        reader = getattr(self.driver, "busy_note", None)
        if reader is None:
            return ""
        try:
            return reader(role) or ""
        except Exception:  # noqa: BLE001 — evidence text must never break a turn
            return ""

    def _abort_verdict(self) -> str:
        """The ⏹ STOP verdict text to mirror on abort — the marker's, or a safe default."""
        try:
            return self.abort_reason() or "aborted by operator"
        except Exception:  # noqa: BLE001 — a reason-read hiccup must not block the abort itself
            return "aborted by operator"

    # ---- card mirroring (the ⛔ / auto-return semantics) ---------------------
    def _note_verdict(self, text: str) -> None:
        """Record a gate's verdict text on the card WITHOUT touching its status.

        A gate saying NEEDS_FIX/FAIL is the pipeline working: the verdict routes back to CO and
        the run carries on. It used to mirror ⛔ onto the card, which made ordinary rework traffic
        indistinguishable on the board from a run the SU had actually killed — and ⛔ reads as
        dead, so a healthy reworking card looked like it had fallen off the rails. ⛔ now means
        exactly one thing: a TERMINAL block (SU adjudication, or an engine fault). Only the SU
        ends a run; a gate only sends work back."""
        train_store.update_card(self.slug, verdict=train_store.clip_verdict(text))

    def _mirror_block(self, text: str) -> None:
        """Mirror ⛔ onto the card (or refresh its verdict text if already ⛔).

        One caller: a BLOCKER mirrors its text while the SU adjudicates (T4a) — the run is
        genuinely PAUSED pending the SU's ruling, which is a real halt worth showing. Does not
        itself end the run (the SU's ruling does, via _terminal_block or _auto_return_if_blocked)."""
        st = self._card_status()
        if st == "in_progress":
            transitions.block(self.slug, text)              # 🚂 → ⛔ (mirror the text)
        elif st == "blocked":
            train_store.update_card(self.slug, verdict=train_store.clip_verdict(text))  # already ⛔ — refresh text

    def _auto_return_if_blocked(self) -> None:
        """The next gate PASS after a NEEDS_FIX: ⛔ → 🚂 (the run keeps going)."""
        if self._card_status() == "blocked":
            transitions.auto_return(self.slug)

    def _terminal_block(self, reason: str) -> str:
        """A TERMINAL blocker: mirror the reason, leave the card STAYING ⛔, end the run.

        After an operator ⏹ STOP the reason is ALWAYS the STOP's verdict: a stop & clear kills
        the run's panes, so whatever fails next (the judge's nudge, a vanished pane, a boot
        that never joins) must not overwrite "⏹ Stopped by operator" with its own text (audit
        2026-10-02, reproduced)."""
        if self.abort_check():
            reason = self._abort_verdict()
        st = self._card_status()
        if st == "in_progress":
            transitions.block(self.slug, reason)
        elif st == "blocked":
            train_store.update_card(self.slug, verdict=train_store.clip_verdict(reason))
        self.status = BLOCKED
        self._audit(reason)
        runs.set_status(self.ctx.run_id, BLOCKED)
        return BLOCKED

    def _ship(self, verdict_text: str) -> str:
        """SU PASS: ✅ SHIPPED. Branch-ready (toggle OFF) or record SU's pushed hash (ON)."""
        self._auto_return_if_blocked()                       # ensure 🚂 before the ship guard
        merge_hash = ""
        if self.merge_enabled:
            merge_hash = extract_merge_hash(verdict_text)
            if not merge_hash:
                self._audit("merge toggle ON but SU reported no push hash — shipping branch-ready")
        transitions.ship(self.slug, verdict_text, merge_hash=merge_hash)
        self.status = SHIPPED
        landed = f"merged {merge_hash}" if merge_hash else "branch-ready"
        self._audit(f"SU PASS — shipped ({landed})")
        # GOAL DOC SELF-FILING (T6): a real merge (not branch-ready) is the doc's cue that the
        # card is actually done — file it todo/→archive/ as an immediate follow-up commit in
        # repo_root. A purely mechanical, reversible move (never SU's merge/push), so it is safe
        # to do here directly; every skip path (no spec_file / no merge / not under todo/ /
        # missing file) is a no-op, logged honestly, and never blocks the ship.
        self._audit(goal_doc.archive_goal_doc(self.card, repo_root=self.ctx.repo_root,
                                               run_id=self.ctx.run_id, merge_hash=merge_hash))
        runs.set_status(self.ctx.run_id, SHIPPED)
        # BRANCH JANITOR (:mod:`conveyor_engine.branch_janitor`): recorded here, ACTED ON later.
        # This loop ENDS at ship (same T4b reasoning below applies to touching the worktree, not
        # just the pane — SU's own git merge/push/deploy-restart may still be running in THIS
        # worktree at this exact instant), so reaping the worktree + deleting the branch happens
        # from the SAME obs-side tick that owns the delayed pane close
        # (:func:`conveyor_engine.branch_janitor.sweep_reap`, called by autofeed once this run's
        # LANDING WINDOW has actually closed — landed marker or the autoclose ceiling, never a
        # guess). All this does is stamp what SU reported so that later sweep has something to
        # act on.
        runs.set_merge_hash(self.ctx.run_id, merge_hash)
        # T4b: the pane close is DELAYED and does NOT happen here. This loop ENDS at ship, so
        # it cannot wait out the delay — and closing right now would race the SU's own terminal
        # step (with merge/push ON its pane is mid-`git push` at this very moment). All this
        # path does is stamp the clock the delay runs on; the obs-side autofeed tick sweeps
        # shipped runs and closes them once the delay has passed
        # (panes.sweep_shipped_panes). SHIPPED only — a blocked/aborted run is never stamped,
        # so it can never be swept.
        runs.set_shipped_at(self.ctx.run_id)
        if self.transport is not None and self.pane_handles:
            if _settings.autoclose_panes_enabled():
                mins = _settings.autoclose_delay_minutes()
                when = "at the next sweep" if mins <= 0 else f"~{mins} min from now"
                self._audit(f"autoclose ON — this run's panes close {when} "
                            f"(delay {mins} min after SHIPPED; the supervisor keeps its pane "
                            f"until then to finish merge+push)")
            else:
                self._audit("autoclose OFF (crew_train.autoclose_panes) — panes left open")
        return SHIPPED

    # ---- main loop ----------------------------------------------------------
    def run(self) -> str:
        """Walk the pipeline to a terminal state; return the final run status string."""
        if not self._wait_aboard():
            return self.status                               # all-aboard timeout → blocked
        self.status = RUNNING
        runs.set_status(self.ctx.run_id, RUNNING)
        return self._drive(0)

    def resume(self, role: str, note: str = "", floor: Optional[int] = None, *,
               overruled: bool = False) -> str:
        """RESUME an ENDED run (``trainctl resume``): re-enter the pipeline at ``role``.

        No all-aboard and no first CO turn — the run already has a history. ``note`` rides
        ``role``'s next turn prompt verbatim (the verdict or ruling it resumes from) and
        ``floor`` is the log index that turn counts entries from, exactly like the first turn
        after a HOLD. A pane that is gone is re-spawned by the ordinary lazy-spawn path, its
        bootstrap carrying the note, and it must post a FRESH join (the old join is in the log
        already, so "has it ever joined" would answer before the new pane booted).

        ``overruled`` restores the run's spent overrule (MAX ONE per RUN, and a resume is the same
        run): when its history shows an accepted OVERRULED, any later blocker goes terminal with
        no second adjudication, exactly as if the run had never stopped."""
        self.overruled = bool(overruled)
        self.status = RUNNING
        runs.set_status(self.ctx.run_id, RUNNING)
        self._fresh_spawn.clear()     # re-attached panes were briefed long ago — each owes a prompt
        if note:
            self._notes[role] = note
        if floor is not None:
            self._grant_floor[role] = floor
        self._rejoin_after = sensing.newest_entry_index(self._log())
        # A hold the last driver could still have FINISHED BY ITSELF (its own line typed, its Enter
        # refused): the pending context and its one-shot outcome come back from run.json — the
        # resumed turn looks at that pane first (card send-gate-finish-the-train-s-own-send)
        held = runs.get_hold(self.ctx.run_id)
        fin = held.get("finish") if isinstance(held.get("finish"), dict) else None
        if fin and not held.get("resolved_at") and fin.get("cause") in ("unread", "own-text"):
            self._pending_finish = {"to": str(held.get("to") or role), **fin}
        # SECOND CODER: a switch survives the stop — the resumed run's coder step stays CO2's.
        self._coder_trigger = floor if role == "CO" else None
        self._sync_coder_switch(self._coder_trigger)
        # A blocker's ADJUDICATION the last driver left pending (a hold met mid-adjudication, a
        # driver that died waiting for the judge): it resumes FIRST — the same blocker, waiting
        # for the judge, never retyping its prompt or follow-up (audit rework #5)
        pend = runs.get_pending_adjudication(self.ctx.run_id)
        if pend.get("blocker"):
            self._pending_adjudication = dict(pend)
            # every OPERATOR RULING already in the log was consumed — by the hold it answered, or
            # by this resume's note: the adjudication's own HOLD needs a NEW one
            earlier = sensing.operator_rulings_after(self._log(), -1)
            if earlier:
                self._ruling_consumed = max(self._ruling_consumed, earlier[-1]["index"])
            self._audit(f"RESUMED with the supervisor's adjudication of a blocker still pending — "
                        f"it resumes first: {pend['blocker'].get('text', '')}")
            nxt = self._settle_blocker(pending=dict(pend))
            if nxt is None:
                return self.status
            return self._drive(nxt)
        return self._drive(ORDER.index(role))

    def _spawn_role(self, role: str) -> bool:
        """Lazily spawn ``role``'s pane (its first pipeline turn, or a RESUME whose pane is gone).

        Its bootstrap carries the turn, so the role is marked fresh (no second prompt). A note
        pending for the role (a resume's verdict/ruling) rides the bootstrap instead of the
        skipped turn prompt. ``role`` is a SEAT: for ``CO2`` the pending note is the CO step's,
        and the bootstrap also carries the takeover note (why the run switched, and the verdict
        that triggered it — verbatim)."""
        step = "CO" if role == "CO2" else role
        self._audit(f"lazy-spawning pane for {role}...")
        pointer = briefings.briefing_pointer_fn(self.ctx)
        note = pending_note = self._notes.pop(step, "")
        if role == "CO2":
            note = " ".join(x for x in (self._takeover_text(), note) if x)
        # A pane born NOW cannot have acted on a ruling before it existed: count its entries from
        # its own turn's grant, or its "joined" line would read as a progress note.
        self._grant_floor.pop(step, None)
        briefing_fn = ((lambda r, c, x: f"{pointer(r, c, x)} {note}") if note else pointer)
        try:
            handle = self._spawn_and_brief(role, briefing_fn)
        except panes.PopupRefused as exc:
            if panes.is_not_delivered(exc) and self._undelivered_pane(role, exc):
                if pending_note:
                    self._notes[step] = pending_note     # a setup step: it rides the briefing
                raise
            # nothing was typed into the pop-up; keep the pane for the operator and the resume —
            # with its setup checkpoint (the steps it already took are never typed again)
            self._unbriefed[role] = exc.handle
            self._save_setup_checkpoints()
            if pending_note:
                self._notes[step] = pending_note         # it rides the eventual briefing
            recorded = {r: h.session_id for r, h in self.pane_handles.items()}
            recorded[role] = exc.handle.session_id
            runs.set_panes(self.ctx.run_id, recorded)
            raise
        if handle is None:
            return False
        self.pane_handles[role] = handle
        self._fresh_spawn.add(role)   # its bootstrap carries this turn — no 2nd prompt
        if hasattr(self.driver, "handles"):
            self.driver.handles[role] = handle
        runs.set_panes(self.ctx.run_id, {r: h.session_id for r, h in self.pane_handles.items()})
        runs.reopen_pane(self.ctx.run_id, role)      # a re-spawned seat is open again (resume)
        return True

    def _restore_setup_checkpoints(self) -> None:
        """A RESUMED run (a new driver) re-attaches every live pane as if briefed; a pane its last
        driver stopped mid-setup is taken back out and set up from its checkpoint instead (never
        taken for briefed, never retyped). A checkpoint whose pane is gone is dropped (that seat
        is spawned afresh, its whole setup run once)."""
        try:
            recorded = runs.get_setup_checkpoints(self.ctx.run_id)
        except Exception:  # noqa: BLE001 — no run.json: nothing to restore
            return
        for seat, cp in recorded.items():
            h = self.pane_handles.get(seat)
            if h is None or not isinstance(cp, dict) or str(cp.get("pane")) != h.session_id:
                continue
            self.pane_handles.pop(seat, None)
            if hasattr(self.driver, "handles"):
                self.driver.handles.pop(seat, None)
            self._fresh_spawn.discard(seat)
            self._unbriefed[seat] = h
            self._resume_after[seat] = int(cp.get("after", -1))
        if recorded:
            self._save_setup_checkpoints()           # drops the ones whose pane is gone

    def _setup_progress(self, seat: str, index: int) -> None:
        """Setup step ``index`` of ``seat``'s pane was taken: the checkpoint moves to it."""
        self._resume_after[seat] = max(int(index), int(self._resume_after.get(seat, -1)))

    def _save_setup_checkpoints(self) -> None:
        cps = {seat: {"pane": self._unbriefed[seat].session_id, "after": idx}
               for seat, idx in self._resume_after.items() if seat in self._unbriefed}
        try:
            runs.set_setup_checkpoints(self.ctx.run_id, cps)
        except Exception:  # noqa: BLE001 — bookkeeping is never worth a failed run
            pass

    def _undelivered_pane(self, seat: str, exc) -> bool:
        """A NOT DELIVERED met while ``seat``'s pane was set up or briefed (card 2026-11-28):
        at the BRIEFING the pane is adopted as briefed (once the operator submits it, it is — it
        is never briefed a second time); at a SETUP step the pane is kept for the ruling, which
        resumes its setup AFTER that step (never retyping it) and then briefs it (audit rework
        #2). Always True (the caller raises on)."""
        idx = getattr(exc, "step_index", None)
        if idx is None:
            self._adopt_undelivered(seat, exc.handle)
            self._resume_after.pop(seat, None)
            self._save_setup_checkpoints()
            return True
        self._unbriefed[seat] = exc.handle
        self._resume_after[seat] = max(int(idx), int(self._resume_after.get(seat, -1)))
        self._save_setup_checkpoints()
        recorded = {r: h.session_id for r, h in self.pane_handles.items()}
        recorded[seat] = exc.handle.session_id
        runs.set_panes(self.ctx.run_id, recorded)
        panes.bind_pane(exc.handle, seat, self.ctx.run_id)
        return True

    def _adopt_undelivered(self, seat: str, handle) -> None:
        """A pane whose briefing was typed but NOT DELIVERED (card 2026-11-28): it is this seat's
        pane from now on, as if briefed — after the operator's ruling the run waits for its join,
        and its bootstrap carries its first turn. Typing the briefing again would be a retype."""
        self.pane_handles[seat] = handle
        self._fresh_spawn.add(seat)
        if hasattr(self.driver, "handles"):
            self.driver.handles[seat] = handle
        runs.set_panes(self.ctx.run_id, {r: h.session_id for r, h in self.pane_handles.items()})
        panes.bind_pane(handle, seat, self.ctx.run_id)

    def _drive(self, i: int) -> str:
        """The pipeline from ``ORDER[i]`` to a terminal state (the body of :meth:`run`)."""
        while True:
            if self.abort_check():
                return self._terminal_block(self._abort_verdict())
            role = ORDER[i]
            if role == "CO":
                # SECOND CODER: is this coder step the switched-to coder's? (durable: from the log)
                self._sync_coder_switch(self._coder_trigger)
            seat = self._seat(role)

            # Lazily spawn the seat's pane if it does not exist yet (AU and SU; CO2 after a switch)
            if seat not in self.pane_handles and self.transport is not None:
                try:
                    spawned = self._spawn_role(seat)
                except panes.PopupRefused as exc:            # POP-UP at its boot: HOLD, never type
                    resume_at = self._hold_for_operator(self._popup_hold(exc.line(), step=role,
                                                                          exc=exc))
                    if resume_at is None:
                        return self.status                   # terminal ⛔ (cap / ⏹ STOP)
                    self._coder_trigger = None
                    i = ORDER.index(resume_at)
                    continue
                if not spawned:
                    return self._terminal_block(f"failed to spawn pane for {seat}")

            # Ensure this seat has joined before executing its turn
            if not self._wait_role_aboard(seat):
                return self._terminal_block(f"role {runs.ROLE_TOKEN[seat]} failed to join in time")

            outcome, payload = self._run_turn(role)
            if outcome == "quota":                           # a USED-UP quota: a WAIT, by itself
                resume_at = self._hold_for_operator(self._quota_hold(
                    payload, step=role, screen=self._read_screen(seat)))
                if resume_at is None:
                    return self.status                       # terminal ⛔ (cap / ⏹ STOP)
                self._coder_trigger = None
                i = ORDER.index(resume_at)
                continue
            if outcome in ("handoff", "verdict"):
                self._quota_attempts.pop(seat, None)         # the back-off starts over
            if outcome in ("popup", "not_delivered"):        # a send met a pop-up, or its text
                hold = (self._popup_hold(payload, step=role)  # stayed in the box: HOLD, never type
                        if outcome == "popup" else self._not_delivered_hold(payload, step=role))
                resume_at = self._hold_for_operator(hold)
                if resume_at is None:
                    return self.status                       # terminal ⛔ (cap / ⏹ STOP)
                self._coder_trigger = None
                i = ORDER.index(resume_at)
                continue
            if outcome == "blocker":                         # T4a: ONE gated SU adjudication turn
                nxt = self._settle_blocker(payload)
                if nxt is None:
                    return self.status                       # terminal ⛔ (REAL / cap / STOP)
                i = nxt
                continue
            if outcome == "operator_question":               # HOLD for the operator's answer
                self._consumed.add(payload["index"])  # a gate's QUESTION is a verdict — never stale-noted
                asker = payload["role"]
                resume_at = self._hold_for_operator(OperatorHold(
                    question=sensing.operator_question_text(payload["text"]),
                    to="SU" if asker == runs.ROLE_TOKEN["SU"] else "CO",
                    grant=payload["index"], index=payload["index"], source="question"))
                if resume_at is None:
                    return self.status                       # terminal ⛔ (cap / ⏹ STOP)
                self._coder_trigger = None
                i = ORDER.index(resume_at)
                continue
            if outcome in ("blocked", "timeout"):
                reason = payload or f"turn timeout for {runs.ROLE_TOKEN[seat]} — run blocked"
                return self._terminal_block(reason)
            if outcome == "handoff":                         # CO finished a non-gate turn
                i += 1
                continue
            # outcome == "verdict" → payload is (kind, verdict_text)
            kind, verdict_text, vidx = payload
            self._consumed.add(vidx)          # T4a.4: this verdict has ROUTED — never re-noted
            if kind == "PASS":
                if role == "SU":
                    return self._ship(verdict_text)          # terminal PASS
                self._auto_return_if_blocked()               # AU PASS clears a prior ⛔
                i += 1                                        # advance AU → SU
            else:                                            # NEEDS_FIX / FAIL → back to CO
                self.rework += 1
                self._note_verdict(verdict_text)             # text only — the card STAYS 🚂
                self._audit(f"{kind} from {runs.ROLE_TOKEN[role]} — {REWORK_ROUTE}{self.rework})")
                # the verdict that routes the coming coder step: a CODER SWITCH filed BEFORE it
                # sends this round to coder 2, one filed after leaves it with coder 1
                self._coder_trigger, self._route_verdict = vidx, verdict_text
                i = _CO_INDEX

    # ---- all-aboard ---------------------------------------------------------
    def _wait_aboard(self) -> bool:
        """Wait until Coder (CO) posts a join line to start the implementation phase."""
        tok = runs.ROLE_TOKEN["CO"]
        pending = self._initial_hold
        self._initial_hold = None
        if pending is not None:
            # The departure met a NOT DELIVERED setting up or briefing the CO (card 2026-11-28):
            # the run HOLDS here — panes alive, workspace kept — until the operator rules. At the
            # briefing the pane is then the CO's; at a setup step it is set up from the NEXT step
            # and briefed below (the failed step is never retyped).
            if getattr(pending, "step_index", None) is not None:
                self.pane_handles.pop("CO", None)
                if hasattr(self.driver, "handles"):
                    self.driver.handles.pop("CO", None)
            self._undelivered_pane("CO", pending)
            if self._hold_for_operator(self._popup_hold(pending.line(), step="CO",
                                                        exc=pending)) is None:
                return False                                 # terminal ⛔ (cap / ⏹ STOP)
        if "CO" not in self.pane_handles and self.transport is not None:
            self._audit("lazy-spawning coder (CO) in all-aboard...")
            briefing_fn = briefings.briefing_pointer_fn(self.ctx)
            while True:
                try:
                    handle = self._spawn_and_brief("CO", briefing_fn)
                    break
                except panes.PopupRefused as exc:
                    if panes.is_not_delivered(exc):
                        # typed, not taken: HOLD; a briefing -> it is the CO's pane; a setup
                        # step -> the loop goes round and sets it up from the NEXT step
                        self._undelivered_pane("CO", exc)
                        if self._hold_for_operator(self._popup_hold(exc.line(), step="CO",
                                                                   exc=exc)) is None:
                            return False
                        if "CO" in self.pane_handles:
                            handle = None
                            break
                        continue
                    # POP-UP at its boot (or later): HOLD, never type; its checkpoint is kept
                    self._unbriefed["CO"] = exc.handle
                    self._save_setup_checkpoints()
                    runs.set_panes(self.ctx.run_id, {"CO": exc.handle.session_id})
                    if self._hold_for_operator(self._popup_hold(exc.line(), step="CO",
                                                               exc=exc)) is None:
                        return False                         # terminal ⛔ (cap / ⏹ STOP)
            if handle is not None:
                self.pane_handles["CO"] = handle
                self._fresh_spawn.add("CO")       # its bootstrap carries this turn — no 2nd prompt
                if hasattr(self.driver, "handles"):
                    self.driver.handles["CO"] = handle
                runs.set_panes(self.ctx.run_id, {r: h.session_id for r, h in self.pane_handles.items()})
            elif "CO" not in self.pane_handles:
                self._terminal_block("failed to spawn coder pane")
                return False

        deadline = self.clock() + config.CREW_ALL_ABOARD_S
        while self.clock() < deadline:
            if self.abort_check():
                self._terminal_block(self._abort_verdict())
                return False
            js = sensing.join_status(self._log(), [tok])
            if js.get(tok):
                self._audit("coder is aboard — starting implementation phase")
                return True
            self.sleep(config.CREW_POLL_S)
        self._terminal_block("all-aboard timeout — coder failed to join")
        return False

    def _joined(self, role: str) -> bool:
        """Has ``role`` joined? On a RESUMED run a re-spawned pane must join AGAIN — only a join
        after the resume point counts for a role whose pane this loop spawned."""
        tok = runs.ROLE_TOKEN[role]
        if self._rejoin_after is not None and role in self._fresh_spawn:
            return any("joined" in e["text"].lower() for e in
                       sensing.entries_after(self._log(), self._rejoin_after, roles=frozenset({tok})))
        return bool(sensing.join_status(self._log(), [tok]).get(tok))

    def _wait_role_aboard(self, role: str) -> bool:
        """Wait until the specific role posts a join line before executing its turn."""
        tok = runs.ROLE_TOKEN[role]
        if self._joined(role):
            return True
        self._audit(f"waiting for {tok} to join the run...")
        deadline = self.clock() + config.CREW_ALL_ABOARD_S
        while self.clock() < deadline:
            if self.abort_check():
                return False
            if self._joined(role):
                self._audit(f"{tok} has joined the run")
                return True
            self.sleep(config.CREW_POLL_S)
        return False

    # ---- one turn -----------------------------------------------------------
    def _nudge_when_settled(self, role: str, pane: str, text: str, *,
                            grant: Optional[int] = None, tok: Optional[str] = None,
                            is_gate: Optional[bool] = None,
                            before_send: Optional[Callable[[], None]] = None) -> dict:
        # TRAIN-MODULE: settled-pane prompt delivery — see /train + docs/archive/CREW_TRAIN_PLAN.md
        """Deliver a turn prompt only into a SETTLED pane (T4a.1 delivery hardening).

        A busy claude pane (generating, or running its stop hook just past visual idle)
        eats typed input with zero echo — proven live in run 2026-07-06_0001. Wait until
        the sensor reports the pane settled (bounded by ``_NUDGE_SETTLE_MAX_S`` — after
        that, send anyway and let the delivery re-nudge catch a residual swallow), then
        hold ``_NUDGE_EXTRA_SETTLE_S`` of extra quiet before typing.

        If `grant`, `tok`, and `is_gate` are provided, checks if the role has already
        completed its turn (written a verdict or entry) while waiting, and if so,
        skips the nudge to prevent double prompting.

        ``before_send`` is called after every wait, immediately before the text is typed — where a
        caller records the entry boundary only what the role files AFTER this message may cross.
        """
        deadline = self.clock() + _NUDGE_SETTLE_MAX_S
        while self.clock() < deadline:
            if self._turn_already_done(grant, tok, is_gate):
                return {"ok": True, "skipped": True}
            done, _state = self.sensor.is_done_with_turn(pane, self.clock())
            if done:
                break
            self.sleep(config.CREW_POLL_S)

        # Check for early completion one last time before the final settle sleep.
        if self._turn_already_done(grant, tok, is_gate):
            return {"ok": True, "skipped": True}

        self.sleep(_NUDGE_EXTRA_SETTLE_S)
        # ...and RE-CHECK after that 10s sleep. The settle gap is exactly the window in which a
        # pane that just stopped files its result (that is WHY it stopped), so the check above is
        # stale by the time we type. Sending anyway lands an "append exactly one verdict now"
        # AFTER the gate already filed one — which can induce a DUPLICATE verdict (confirmed live,
        # TTS-2 run 2026-07-17_0006 auditor). One extra read closes the race; a role that has not
        # finished is unaffected.
        if self._turn_already_done(grant, tok, is_gate):
            return {"ok": True, "skipped": True}
        if before_send is not None:
            before_send()
        return self._nudge(role, text)

    def _turn_already_done(self, grant: Optional[int], tok: Optional[str],
                           is_gate: Optional[bool]) -> bool:
        """Has this role already delivered its turn's result? (None args ⇒ no opinion, False.)

        FINISHED means the role's OWN completion signal, never merely "it said something": a gate
        owes a `DECISION:` verdict, the CO owes an anchored `DONE:` handoff (the WORKER HANDOFF
        GATE — :func:`observatory.log_readers.is_done_entry`). Reading the coder's mid-work
        PROGRESS note as "done" here would swallow its turn prompt: the engine would skip the send
        and then wait for a handoff it never actually asked for."""
        if grant is None or tok is None or is_gate is None:
            return False
        if is_gate:
            v = sensing.newest_verdict_after(self._log(), frozenset({tok}), grant)
            return bool(v and v["role"] == tok)
        return bool(sensing.newest_done_after(self._log(), grant, roles=frozenset({tok})))

    def _run_turn(self, role: str):
        """Send the turn prompt, then wait for idle + a new entry/verdict from this role.

        Returns one of: ``("handoff", None)`` · ``("verdict", (kind, text))`` ·
        ``("blocker", text)`` (a real ``BLOCKER:`` entry — routed to SU adjudication) ·
        ``("operator_question", entry)`` (a ``QUESTION: OPERATOR:`` — the run HOLDS) ·
        ``("blocked", reason)`` · ``("timeout", None)``. COPY-adapt of ``engine_a._run_turn``
        with the operator-pause self-heal kept intact (sync form).

        ``role`` is the logical pipeline STEP (its notes, grant floor and gate-ness); every pane
        and log-token touch uses its SEAT (:meth:`_seat` — the second coder's after a switch)."""
        step, role = role, self._seat(role)
        tok = runs.ROLE_TOKEN[role]
        if not self.driver.pane_exists(role):
            return ("blocked", f"pane for {tok} is gone")

        pane = self.driver.pane_id(role)
        grant = sensing.newest_entry_index(self._log())
        floor = self._grant_floor.pop(step, None)
        if floor is not None:                                # first turn after an OPERATOR RULING
            grant = min(grant, floor)
        is_gate = step in GATE_ROLES
        # LAZY-SPAWN first turn — consume ON ENTRY (even an eager early-return spends it, so a
        # later rework/re-review turn of this role always gets its normal prompt).
        fresh = role in self._fresh_spawn
        self._fresh_spawn.discard(role)
        # a ruling that arrived while the train's own Enter was going in: the role has never seen
        # it, so nothing it filed before it counts as acting on it (no eager completion)
        late = step in self._late_ruling
        self._late_ruling.discard(step)

        # Eager completion check before sending the nudge prompt. Same contract as
        # `_turn_already_done`: a gate owes a verdict, the CO owes an anchored `DONE:` handoff —
        # a progress note completes nothing.
        if late:
            pass
        elif is_gate:
            v = sensing.newest_verdict_after(self._log(), frozenset({tok}), grant)
            if v and v["role"] == tok:
                if floor is not None:
                    self._notes.pop(step, None)              # it already acted on the ruling
                return ("verdict", (v["kind"], v["text"], v["index"]))
        else:
            dn = sensing.newest_done_after(self._log(), grant, roles=frozenset({tok}))
            if dn:
                if floor is not None:
                    self._notes.pop(step, None)              # it already acted on the ruling
                return ("handoff", None)

        note = self._notes.pop(step, "")                     # a ruling, delivered verbatim
        ruling = note                                        # …before any NOTE is added below
        if is_gate:
            # T4a.4 — EAGER-VERDICT fast path (live: hello run's SU PASSed 5s BEFORE AU
            # finished; the stale verdict can't count, but silently waiting 120s for the
            # re-delivery net was the old cost). Tell the gate up front, get a fresh one.
            stale = sensing.newest_verdict_after(self._log(), frozenset({tok}), -1)
            if (stale is not None and stale["index"] <= grant
                    and stale["index"] not in self._consumed):
                note = ((note + " ") if note else "") + (
                    f"NOTE: the verdict you filed at {stale['ts']} PREDATES this gate's "
                    f"trigger and cannot count — RE-AFFIRM or REVISE with one fresh "
                    f"verdict now.")
        prompt = briefings.turn_prompt(role, self.ctx, note)
        # LAZY-SPAWN first turn: the pane was born for this turn and its bootstrap already
        # carried the "begin now" trigger — sending the turn prompt too made it land MID-WORK
        # (the agent starts from the briefing immediately, so settled-idle only reappears
        # mid-checklist). Skip the send ONCE; `prompt` stays armed for the 120s delivery
        # re-nudge below, which still rescues a fresh agent that stalls without an entry.
        pf = self._pending_finish if (self._pending_finish or {}).get("to") == step else None
        if pf is not None:
            self._pending_finish = None
            stopped = self._finish_on_resume(step, role, pf)
            if stopped is not None:
                return stopped
        finished = step in self._finished_turn
        self._finished_turn.discard(step)
        sub = self._resume_submitted.pop(step, None)
        if fresh:
            r = {"ok": True}
        elif finished and ruling:
            # the turn message went in by the train's own Enter, but a RULING came with it
            # (audit rework #9): the ruling goes to the role as its OWN message — the turn is
            # never typed again — once the pane has settled, and only what the role files after
            # it counts — the boundary is taken AFTER the wait, right before the ruling is typed
            # (audit rework #10): a result the role files for the old message while the train
            # waits for its pane to settle never counts as acting on the ruling
            # …and BOUND TO ITS SUBMISSION (audit reworks #11, #12): the live transport answers
            # any catalogued pop-up, types the line, looks, re-checks the screen and only then
            # writes the line's OWN Enter — the boundary is taken at the instant THAT Enter goes
            # to ptyd (panes.on_line_submit: never a pop-up answer's Enter), so a result filed
            # while the ruling was still only a draft in the box never counts, while a fast
            # answer after the submit does. A transport that never writes through the funnel
            # keeps the boundary taken right before it typed.
            prompt = briefings.ruling_prompt(role, self.ctx, ruling)
            mark: dict = {}

            def _before_typing() -> None:
                mark.setdefault("grant", sensing.newest_entry_index(self._log()))

            def _at_submit() -> None:
                mark["grant"] = sensing.newest_entry_index(self._log())
            with panes.on_line_submit(_at_submit):
                r = self._nudge_when_settled(role, pane, prompt, before_send=_before_typing)
            grant = mark["grant"] if "grant" in mark else sensing.newest_entry_index(self._log())
        elif finished:
            if sub is not None:
                grant = sub              # a resume's leftover line: from its own submission
            # the hold FINISHED this turn's message itself (one Enter, DELIVERED — card send-gate-
            # finish-the-train-s-own-send): the role is already on it; nothing is typed again
            self._notes.pop(step, None)
            r = {"ok": True, "sent": True, "delivery": {"delivered": True, "state": "delivered",
                                                        "line": "DELIVERED"}}
        else:
            r = self._nudge_when_settled(role, pane, prompt, grant=grant, tok=tok, is_gate=is_gate)     # T4a.1: never type into a busy pane
        stopped = self._send_stopped(role, r, "turn message")   # a NOT DELIVERED first: its
        if stopped is not None:                                  # text reached the pane
            return stopped
        if not r.get("ok"):
            return ("blocked", f"could not prompt {tok}: {r.get('error')}")

        prompt_sent_ts = self.clock()                        # T4a.1 delivery-verification state
        seen_active = r.get("skipped", False)
        # The 120 s net below never sends a prompt AGAIN once the send carried a delivery verdict
        # (card 2026-11-28, audit rework #2): DELIVERED means a quiet agent took it — a second copy
        # is a retype — and a NOT DELIVERED has already stopped the turn. It still delivers a
        # prompt that was never sent (a fresh spawn's) or whose transport cannot say.
        delivery_renudged = bool(r.get("skipped", False) or r.get("delivery"))
        # TAIL-CHANGE ACTIVITY GUARD: baseline the pane tail at send time. On each poll a CHANGED
        # fingerprint means the pane is alive (opencode's busy render never trips PaneState
        # PROCESSING) → set seen_active + feed the IdleTimer as active + never fire the re-nudge.
        # None ⇒ this driver has no tail read path (DryRun / scripted tests) ⇒ today's behavior.
        tail_fp = self._tail_fp(role)
        tail_changed_t: Optional[float] = None   # clock of the LAST observed tail change (None = never)
        # PROCESS-TREE LIVENESS state: when the SCREEN (settled-idle + tail window) last looked
        # alive, and when we last said so in the log. A turn is "extended" exactly while the screen
        # is quiet but the pane's process tree is working — that is the case the log must show.
        screen_active_t = prompt_sent_ts
        proc_busy_t: Optional[float] = None      # clock of the LAST positive process reading
        proc_noted_t: Optional[float] = None
        # CLI-STATUS LIVENESS state. `status_tok` is the last token seen; `status_live_t` the clock
        # of the last reading that counted as WORK. For a MOVEMENT CLI the very first sighting only
        # BASELINES the counter (exactly like ProcActivity's first CPU sample) — a counter has not
        # moved until we have two readings, so a pane frozen mid-render can never claim liveness
        # from one look at its stale meter.
        status_tok: Optional[str] = None
        status_live_t: Optional[float] = None
        nudged = False
        nudge_ts = 0.0
        popup_seen: Optional[str] = None          # a blocking pop-up seen on the previous poll
        popup_since: Optional[float] = None       # ...and since when, unchanged
        dismiss_seen: Optional[str] = None        # a dismiss pop-up seen on the previous poll
        dismissed = 0                             # dismiss pop-ups closed with Esc this turn
        dismiss_failed = 0                        # ...and Esc presses that did not close one
        dismiss_why = ""
        dismiss_since: float = 0.0                # when the current dismiss pop-up was first seen
        upsell_seen: Optional[str] = None         # a decline-upsell pop-up seen on the previous poll
        upsell_id: Optional[str] = None           # catalogue id of the consecutive upsell sighting
        upsell_answered = 0                       # decline-upsell pop-ups answered this turn
        upsell_failed = 0                         # ...and answer attempts that did not clear one
        upsell_why = ""
        upsell_since: float = 0.0                 # when the current decline-upsell pop-up was first seen
        upsell_pre_screen = ""                    # verified pre-answer capture (fallback for notices)
        popup_noted = False                       # the busy-tree wait on a pop-up was logged
        ask_quiet_since: Optional[float] = None   # gate logged, no verdict, no liveness — since when
        asking_since: Optional[float] = None
        # Operator-pause latches (verbatim intent from engine_a): when a gate stalls without a
        # verdict, or a pane parks on a permission/login prompt, SUSPEND the turn timeout and
        # keep polling — auto-resume the moment a verdict/entry appears. Only a generous finite
        # backstop blocks a truly abandoned run. This is the self-heal that recovered real crews.
        verdict_alerted = False   # gate posted chatter but no verdict (sticky for the turn)
        asking_alerted = False    # pane parked on a prompt (cleared when it resumes)
        done_nudged = False       # worker logged but filed no `DONE:` -> asked once for it
        done_nudge_ts = 0.0
        done_alerted = False      # worker still has not handed off (sticky for the turn)
        paused_since: Optional[float] = None
        timer = sensing.IdleTimer(self.clock(), idle_s=config.CREW_TURN_IDLE_TIMEOUT_S,
                                  hard_s=config.CREW_TURN_TIMEOUT_S)
        while True:
            if self.abort_check():
                return ("blocked", self._abort_verdict())
            now = self.clock()
            done, pstate = self.sensor.is_done_with_turn(pane, now)
            # TAIL-CHANGE ACTIVITY GUARD: a changed pane tail == the pane is doing something
            # (CLI-agnostic; catches opencode's PROCESSING-invisible busy render). Feed it to the
            # IdleTimer as activity and latch seen_active so the delivery re-nudge can't false-fire
            # into a busy pane. Only meaningful when the driver exposes a tail read path.
            if tail_fp is not None:
                cur_fp = self._tail_fp(role)
                if cur_fp is not None and cur_fp != tail_fp:
                    tail_fp = cur_fp
                    tail_changed_t = now
                    seen_active = True
            # ALIVE = the tail changed RECENTLY (not necessarily on this very poll) — a busy
            # opencode spinner repeats frames, so consecutive captures are often identical.
            tail_alive = (tail_changed_t is not None
                          and (now - tail_changed_t) < _TAIL_LIVENESS_S)
            # PROCESS-TREE LIVENESS (run 2026-07-13_0002): both signals above are the SCREEN, and a
            # long single-tool turn (a 15-min test suite behind claude's static running-tool box)
            # freezes the screen while the agent works hardest. The pane's process tree cannot lie:
            # a descendant burning CPU IS the role working. Screen quiet + tree working = alive.
            if self._proc_busy(role):
                proc_busy_t = now
                # The tree is working ⇒ the prompt provably landed and the pane is NOT stalled:
                # latch it exactly like a tail change, so the 120s delivery re-nudge can never fire
                # a duplicate prompt into a pane that is mid-test-suite.
                seen_active = True
            # ALIVE = the tree was busy RECENTLY (not necessarily on this very poll) — real work is
            # bursty and dips below the threshold during I/O lulls (see _PROC_LIVENESS_S).
            proc_alive = (proc_busy_t is not None
                          and (now - proc_busy_t) < _PROC_LIVENESS_S)
            # CLI-STATUS LIVENESS: the CLI's own "I am working" line. PRESENCE-class CLIs
            # (opencode/antigravity) have no counter, so the line being on screen IS the signal;
            # MOVEMENT-class CLIs (claude/codex/grok) only count when their counter actually
            # CHANGED, so a frozen meter never holds a turn open.
            tok_now = self._status_busy(pane)
            if tok_now is not None:
                if holo_terminal.status_busy_is_presence(tok_now):
                    status_live_t = now
                elif status_tok is not None and tok_now != status_tok:
                    status_live_t = now
                status_tok = tok_now
            status_alive = (status_live_t is not None
                            and (now - status_live_t) < _STATUS_LIVENESS_S)
            if status_alive:
                # The CLI says it is mid-turn ⇒ the prompt provably landed and the pane is not
                # stalled: latch it like a tail change so the delivery re-nudge cannot fire a
                # duplicate prompt into a pane that is merely thinking server-side.
                seen_active = True
            screen_alive = (not done) or tail_alive
            if screen_alive:
                screen_active_t = now
            # IDLE-based timer: an actively-working pane keeps its turn alive; only a settled-idle
            # pane making no progress counts down toward the timeout. A changing tail is progress
            # even when PaneState reads IDLE (opencode busy render) — and so is a busy process tree,
            # even when the tail is frozen too (claude's static tool box). BOTH quiet = the pane is
            # genuinely stalled and the timeout runs exactly as it always did.
            timer.mark(now, active=screen_alive or proc_alive or status_alive)
            # EVIDENCE (goal): say so in the run log when the process signal is the ONLY thing
            # holding this turn open — i.e. the screen has been quiet longer than the idle timeout,
            # which is precisely when the old engine would have blocked the run. Repeated at most
            # every _PROC_EXTEND_NOTE_S so a 15-minute tool call leaves a trail, not a flood.
            if proc_alive and not screen_alive and not status_alive:
                quiet_for = now - screen_active_t
                if (quiet_for >= config.CREW_TURN_IDLE_TIMEOUT_S
                        and (proc_noted_t is None
                             or (now - proc_noted_t) >= _PROC_EXTEND_NOTE_S)):
                    proc_noted_t = now
                    detail = self._busy_note(role)
                    self._audit(f"{tok} tail quiet {int(quiet_for)}s but pane busy"
                                f"{f' ({detail})' if detail else ''} — turn extended")
            # POP-UP GUARD, MID-TURN (audit, rework #1): a pop-up can appear AFTER the prompt went
            # in — the CLI draws a modal while the agent works, and the pane then sits on it. Read
            # only while the CLI is not showing its own busy line; a busy poll keeps what earlier
            # polls saw (audit of 774f615: clearing it let a flickering state read hide a pop-up).
            # * A DISMISS pop-up (the codex content filter's rewrite menu, which ends the reply it
            #   stops), seen twice unchanged on a screen that has stopped moving, is closed with Esc
            #   (:meth:`_close_dismiss_popup`, verified gone) and the role is told to carry on — at
            #   most _DISMISS_PER_TURN times per turn, then the run stops for the operator.
            # * Any other blocking pop-up (one nobody catalogued, or the codex update menu) still
            #   there on the next poll HOLDS the run for the operator, quoting the screen, and is
            #   never answered from here — but only once the pane shows no sign of work (see
            #   _POPUP_BUSY_HOLD_S: a working pane is not waiting for a key).
            if pstate != "PROCESSING":
                pv = self._blocking_popup(role)
                if pv is not None and pv.state == "known" and pv.entry.kind == popups.DISMISS:
                    popup_seen = popup_since = upsell_seen = upsell_id = None
                    upsell_pre_screen = ""
                    fx = popups.flat(pv.excerpt)
                    if fx != dismiss_seen:
                        dismiss_seen, dismiss_since = fx, now  # act only on a menu seen twice
                    elif (tail_alive or status_alive) and now - dismiss_since < _POPUP_BUSY_HOLD_S:
                        pass                         # ...unchanged, on a screen that stopped moving
                                                     # (or that has shown it _POPUP_BUSY_HOLD_S)
                    elif dismissed >= _DISMISS_PER_TURN or dismiss_failed >= _DISMISS_PER_TURN:
                        why = (f"it was closed with Esc {dismissed} times this turn and came back"
                               if dismissed >= _DISMISS_PER_TURN else
                               f"Esc was pressed {dismiss_failed} times and did not close it "
                               f"({dismiss_why})")
                        return ("popup", f"pop-up guard: the {tok} pane is showing "
                                         f"{pv.describe()} mid-turn again — {why}, so nothing more "
                                         f"was typed into it · the pane showed: {pv.excerpt}")
                    else:
                        dismiss_seen = None
                        closed, dismiss_why = self._close_dismiss_popup(role, pv)
                        if not closed:
                            dismiss_failed += 1
                            self._audit(f"{tok} pane: {pv.describe()} stopped the reply mid-turn "
                                        f"— Esc did not close it ({dismiss_why}); looking again")
                        else:
                            dismissed += 1
                            rn = self._nudge(role, _dismiss_nudge(pv, self.ctx.run_dir, tok,
                                                                  is_gate))
                            stopped = self._send_stopped(role, rn, "message")
                            if stopped is not None:
                                return stopped
                            told = ("the role is told to carry on"
                                    if not (isinstance(rn, dict) and rn.get("ok") is False) else
                                    f"but the line telling the role to carry on was not sent "
                                    f"({rn.get('error') or 'send failed'}); the turn's own "
                                    f"reminders still apply")
                            self._audit(f"{tok} pane: {pv.describe()} stopped the reply mid-turn "
                                        f"— closed with Esc (no row picked), {told} "
                                        f"({dismissed}/{_DISMISS_PER_TURN} this turn)")
                        self.sleep(config.CREW_POLL_S)
                        continue
                elif pv is not None and pv.state == "known" and pv.id in _MIDTURN_ANSWER_IDS:
                    popup_seen = popup_since = dismiss_seen = None
                    fx = popups.flat(pv.excerpt)
                    cur_pre = getattr(self, "_last_popup_screen", "")
                    if pv.id != upsell_id:
                        upsell_id = pv.id
                        upsell_pre_screen = cur_pre
                    elif popups.weekly_limit_notice(cur_pre) or not upsell_pre_screen:
                        upsell_pre_screen = cur_pre
                    if fx != upsell_seen:
                        upsell_seen, upsell_since = fx, now    # act only on a menu seen twice
                    elif tail_alive or proc_alive or status_alive:
                        pass                                   # never press keys on a working pane
                    elif upsell_answered >= _DISMISS_PER_TURN or upsell_failed >= _DISMISS_PER_TURN:
                        why = (f"it was answered {upsell_answered} times this turn and came back"
                               if upsell_answered >= _DISMISS_PER_TURN else
                               f"answering it failed {upsell_failed} times ({upsell_why})")
                        return ("popup", f"pop-up guard: the {tok} pane is showing "
                                         f"{pv.describe()} mid-turn again — {why}, so nothing more "
                                         f"was typed into it · the pane showed: {pv.excerpt}")
                    else:
                        pre_cap = upsell_pre_screen
                        upsell_seen = None
                        ok_ans, ans_ids, ans_screen, ans_pre, upsell_why = (
                            self._answer_midturn_popup(role, pv, pre_screen=pre_cap))
                        if not ok_ans:
                            upsell_failed += 1
                            upsell_id = pv.id
                            upsell_pre_screen = (ans_pre if popups.weekly_limit_notice(ans_pre)
                                                 else pre_cap)
                            self._audit(f"{tok} pane: {pv.describe()} appeared mid-turn — "
                                        f"could not answer it ({upsell_why}); looking again")
                        else:
                            upsell_id = None
                            upsell_pre_screen = ""
                            if ans_ids:
                                upsell_answered += 1
                                if "codex-rate-limit-model-switch" in ans_ids:
                                    self._audit_answered_popups(role, ans_ids, ans_screen,
                                                                pre_screen=ans_pre)
                                else:
                                    self._audit(f"{tok} pane: answered {pv.describe()} mid-turn "
                                                f"with '{pv.entry.answer}'")
                            asking_since = None
                            asking_alerted = False
                            if not verdict_alerted and not done_alerted:
                                paused_since = None
                        self.sleep(config.CREW_POLL_S)
                        continue
                else:
                    dismiss_seen = upsell_seen = upsell_id = None
                    upsell_pre_screen = ""
                    if pv is None:
                        popup_seen = popup_since = None
                        popup_noted = False
                    elif popups.flat(pv.excerpt) != popup_seen:
                        popup_seen, popup_since = popups.flat(pv.excerpt), now
                        popup_noted = False
                    elif (not (tail_alive or proc_alive or status_alive)
                          or (not proc_alive and now - popup_since >= _POPUP_BUSY_HOLD_S)
                          or now - popup_since >= _POPUP_PROC_HOLD_S):
                        return ("popup", f"pop-up guard: the {tok} pane is showing "
                                         f"{pv.describe()} mid-turn — nothing was typed into it "
                                         f"· the pane showed: {pv.excerpt}")
                    elif (proc_alive and not popup_noted
                          and now - popup_since >= _POPUP_BUSY_HOLD_S):
                        popup_noted = True
                        self._audit(f"{tok} pane: {pv.describe()} has been on screen "
                                    f"{int(now - popup_since)}s while its process tree works — "
                                    f"nothing is typed into it; the run stops for the operator "
                                    f"when the tree goes quiet, or after "
                                    f"{int(_POPUP_PROC_HOLD_S)}s · the pane shows: {pv.excerpt}")
            if pstate == "PROCESSING":                       # T4a.1: the prompt provably landed
                seen_active = True
            # a BLOCKER from anyone after the grant stops the TURN — the run() loop then gives
            # the SU its one adjudication turn (T4a) instead of exiting outright. T4a.2: the
            # ENTRY (index+text) rides along so the adjudication window opens AT the blocker.
            bl = sensing.scan_blocker_entry(self._log(), grant, exclude_roles=self._muted_roles())
            if bl:
                return ("blocker", bl)
            # An OPERATOR-addressed QUESTION (``QUESTION: OPERATOR: …``) from anyone stops the turn
            # too: only the operator can answer it, so the run HOLDS for their ruling instead of
            # looping CO ⇄ AU around it (run 2026-10-18_0008). Ordinary QUESTIONs fall through.
            oq = sensing.scan_operator_question(self._log(), grant,
                                                exclude_roles=self._muted_roles())
            if oq:
                return ("operator_question", oq)
            # PRIMARY: log-entry detection. A verdict from THIS gate role past the grant is the
            # definitive "turn done" signal — independent of the pane's visual state.
            v = sensing.newest_verdict_after(self._log(), frozenset({tok}), grant)  # T4a.4: scope to the ACTING gate — another role's newer verdict must never mask it
            if is_gate and v and v["role"] == tok:
                return ("verdict", (v["kind"], v["text"], v["index"]))
            # A USED-UP QUOTA (card send-gate-finish-the-train-s-own-send): the CLI stopped on its
            # limit banner and will do no more work until it resets — a QUOTA WAIT, never the
            # turn's timeout nor an ENGINE ERROR. Read on a quiet screen only (never mid-render),
            # and only while the turn is not handed off.
            if pstate != "PROCESSING" and not (tail_alive or status_alive):
                qn = self._quota_now(role)
                if qn is not None and (is_gate or not sensing.newest_done_after(
                        self._log(), grant, roles=frozenset({tok}))):
                    return ("quota", qn)
            ne = sensing.newest_entry_after(self._log(), grant, roles=frozenset({tok}))
            if ne:
                if is_gate:
                    if v and v["role"] == tok:
                        return ("verdict", (v["kind"], v["text"], v["index"]))
                    # LIVENESS FIRST (live 2026-10-02, train run 2026-10-02_0002) — the gate's
                    # twin of the worker-handoff guard below. The ask used to fire the INSTANT a
                    # gate logged anything short of a verdict, with no liveness check at all. An
                    # auditor that logs its findings as it goes (`bin/auditor log`, a first-class
                    # mid-review move) and carries on reviewing therefore got "Append exactly one
                    # verdict now" typed into its pane mid-work — on EVERY round of that run,
                    # ~30s before the verdict it then hurried out, the last one with its own
                    # full-suite check still at 46% ("verification remains incomplete"). A rushed
                    # gate files fewer findings, which is the one thing a gate is for. Hold the
                    # ask while any of the three signals says the gate is working, and then for
                    # a further CREW_VERDICT_ASK_QUIET_S of unbroken quiet: the briefing already
                    # requires a verdict every turn, so this ask is only a backstop and can
                    # afford to be late. Any sign of work restarts the wait; a gate that logs
                    # and then genuinely STOPS without a verdict is still asked exactly once.
                    if screen_alive or proc_alive or status_alive:
                        ask_quiet_since = None
                        self.sleep(config.CREW_POLL_S)
                        continue
                    if not nudged:
                        if ask_quiet_since is None:
                            ask_quiet_since = now
                        if (now - ask_quiet_since) < config.CREW_VERDICT_ASK_QUIET_S:
                            self.sleep(config.CREW_POLL_S)
                            continue
                        nudged = True
                        nudge_ts = self.clock()
                        rn = self._nudge(
                            role,
                            f"Append exactly one verdict now: `{role_command(self.ctx.run_dir, tok)} "
                            f"verdict PASS|NEEDS_FIX|FAIL \"reason\"`.{long_text_hint()}")
                        stopped = self._send_stopped(role, rn, "message")
                        if stopped is not None:
                            return stopped
                        self.sleep(config.CREW_POLL_S)
                        continue
                    # Nudged already. The agent may file the verdict in the SAME poll that
                    # produced a non-verdict entry (codex writes a long line, THEN the verdict a
                    # second later) — give it a full re-nudge window before declaring a stall.
                    if (self.clock() - nudge_ts) < config.CREW_RENUDGE_VERDICT_TIMEOUT_S:
                        self.sleep(config.CREW_POLL_S)
                        continue
                    # TAIL-CHANGE GUARD: if the gate's pane is STILL rendering (opencode 'thinking'
                    # never trips PROCESSING), it is actively working toward its verdict — do NOT
                    # raise a premature "no verdict yet" operator-pause while the tail is alive.
                    # RECENTLY-changed, not changed-this-poll: a spinner that redraws the same
                    # frame twice must not read as a stalled gate (run 2026-07-12_0003).
                    # ...and the same for a BUSY PROCESS TREE with a frozen tail: an auditor's job
                    # is largely "run the suite and check", so the gate is exactly the seat most
                    # likely to sit behind a static long-tool box (run 2026-07-13_0002).
                    if tail_alive or proc_alive or status_alive:
                        self.sleep(config.CREW_POLL_S)
                        continue
                    # No verdict after the window. DON'T die — the gate may be token-stalled or
                    # waiting on the operator. Alert once, suspend the timeout, keep polling; the
                    # verdict-detection at the top resumes routing the moment a verdict is filed.
                    if not verdict_alerted:
                        verdict_alerted = True
                        if paused_since is None:
                            paused_since = self.clock()
                        self._audit(f"{tok}: no verdict yet — needs operator "
                                    f"(paused, will auto-resume when a verdict is filed)")
                    self.sleep(config.CREW_POLL_S)
                    continue
                # THE WORKER HANDOFF GATE (contract §1) — the train's CO has the crew coder's
                # identical haste. Its deliverable is its WORK, which the engine cannot see, so
                # its turn completes on an explicit STATUS CHANGE: a log entry ANCHORED at
                # `DONE:` (what `bin/coder done "summary"` emits), the worker mirror of a gate's
                # `DECISION:`. Everything else it logs is a PROGRESS NOTE and advances nothing.
                # Held exactly like the gate's missing-verdict branch above — nudge once, then
                # alert + operator-pause under the same finite backstop, auto-resuming the
                # instant the handoff lands.
                dn = sensing.newest_done_after(self._log(), grant, roles=frozenset({tok}))
                if not dn:
                    # LIVENESS FIRST (live 2026-09-22, train run 2026-09-22_0004). The reminder
                    # below used to fire the INSTANT a progress note landed, with no liveness
                    # check at all — so a CO that logged "backfill running, here is where I am"
                    # and carried on working got "That was a progress note, not a handoff" typed
                    # straight into its pane, mid-generation, on every turn it dared to log. The
                    # GATE was never the problem: `dn` still holds the run and every `continue`
                    # below is untouched, so a note still advances exactly nothing. The problem
                    # was REMINDING a role we can PROVE is working. Apply the same three signals
                    # the post-re-nudge branch already trusts BEFORE the first nudge as well — a
                    # working pane is busy producing the very thing the handoff will describe,
                    # and this is the one nudge in the engine that skipped `_nudge_when_settled`
                    # and so broke the "never type into a busy pane" rule outright. The signals
                    # decay in _TAIL/_PROC/_STATUS_LIVENESS_S, so a CO that logs and then
                    # genuinely STOPS still gets its single reminder — just not mid-sentence.
                    if screen_alive or proc_alive or status_alive:
                        self.sleep(config.CREW_POLL_S)
                        continue
                    if not done_nudged:
                        done_nudged = True
                        done_nudge_ts = self.clock()
                        rn = self._nudge(
                            role,
                            f"That was a progress note, not a handoff — the run cannot advance "
                            f"without one. When (and only when) your turn's work is COMPLETE, "
                            f"finish it with `{role_command(self.ctx.run_dir, tok)} done \"summary\"`."
                            f"{long_text_hint()}")
                        stopped = self._send_stopped(role, rn, "message")
                        if stopped is not None:
                            return stopped
                        self.sleep(config.CREW_POLL_S)
                        continue
                    if (self.clock() - done_nudge_ts) < config.CREW_RENUDGE_VERDICT_TIMEOUT_S:
                        self.sleep(config.CREW_POLL_S)
                        continue
                    # Same liveness guards the gate branch uses: a CO still rendering (opencode
                    # 'thinking') or sitting behind a static long-tool box is working toward its
                    # handoff — never raise a premature operator-pause at a working coder.
                    if tail_alive or proc_alive or status_alive:
                        self.sleep(config.CREW_POLL_S)
                        continue
                    if not done_alerted:
                        done_alerted = True
                        if paused_since is None:
                            paused_since = self.clock()
                        self._audit(f"{tok}: logged but filed no `DONE:` handoff — turn NOT "
                                    f"complete, run held (needs operator; auto-resumes when "
                                    f"the handoff is filed)")
                    # Held for the operator, so the idle/hard timers are suspended — but the same
                    # generous finite backstop still blocks a worker that is never coming back.
                    # This branch `continue`s past the loop's own cap check, so (exactly like
                    # engine_a's plan gate) it must apply the cap itself.
                    if (self.clock() - (paused_since or self.clock())
                            >= config.CREW_OPERATOR_WAIT_TIMEOUT_S):
                        self._audit(f"{tok}: still no `DONE:` handoff after the "
                                    f"{config.CREW_OPERATOR_WAIT_TIMEOUT_S:.0f}s pause cap — blocking")
                        return ("timeout", None)
                    self.sleep(config.CREW_POLL_S)
                    continue
                if done_nudged or done_alerted:
                    self._audit(f"{tok}: handoff received — advancing")
                return ("handoff", None)                      # non-gate role handed off
            # T4a.1 DELIVERY VERIFICATION: no entry yet AND the pane NEVER went active since the
            # prompt — the send was almost certainly eaten (typed mid-generation/stop-hook, zero
            # echo). Re-deliver the SAME prompt exactly ONCE; everything else proceeds as normal.
            if (not delivery_renudged and not seen_active
                    and (now - prompt_sent_ts) >= _DELIVERY_RENUDGE_S):
                delivery_renudged = True
                self._audit(f"{tok}: no activity and no entry {int(now - prompt_sent_ts)}s after "
                            f"the turn prompt — re-delivering it once (first send likely eaten "
                            f"by a busy pane)")
                rn = self._nudge_when_settled(role, pane, prompt)
                stopped = self._send_stopped(role, rn, "message")
                if stopped is not None:
                    return stopped
                self.sleep(config.CREW_POLL_S)
                continue
            # A pane parked on a permission/approval prompt (a real question OR a token-limit/
            # login screen) makes no progress. DON'T kill it — alert once, suspend the timeout
            # while parked, resume automatically when it continues.
            if pstate == "ASKING":
                if asking_since is None:
                    asking_since = self.clock()
                elif (self.clock() - asking_since) >= config.CREW_ASKING_LIMIT_S:
                    if not asking_alerted:
                        asking_alerted = True
                        if paused_since is None:
                            paused_since = self.clock()
                        self._audit(f"{tok} paused — needs operator: answer its question OR "
                                    f"(if token/usage-limited) re-prompt it to continue. "
                                    f"Auto-resumes on progress; blocks only after the pause cap.")
            else:
                asking_since = None
                asking_alerted = False                        # pane resumed → clear the parked latch
                if not verdict_alerted and not done_alerted:
                    paused_since = None                       # no longer paused → reset the wait clock
            # While PAUSED the normal idle/hard timeouts are suspended (a human may take hours),
            # but a GENEROUS finite backstop still blocks a truly abandoned run.
            if verdict_alerted or asking_alerted or done_alerted:
                if (paused_since is not None
                        and (now - paused_since) >= config.CREW_OPERATOR_WAIT_TIMEOUT_S):
                    self._audit(f"{tok}: operator did not return within the "
                                f"{config.CREW_OPERATOR_WAIT_TIMEOUT_S:.0f}s pause cap — blocking")
                    return ("timeout", None)
            elif timer.expired(now):
                return ("timeout", None)
            self.sleep(config.CREW_POLL_S)

    # ---- a pane spawned mid-run: the pop-up guard's resume + the settings-drift alarm -------------
    def _spawn_and_brief(self, seat: str, briefing_fn):
        """Spawn + brief ``seat``'s pane (:func:`panes.spawn_and_brief_role`), re-using the pane a
        pop-up stopped earlier (the operator has answered it and ruled) instead of spawning a second
        one, and checking the CLIs' own settings for drift around its boot (real panes only).
        :class:`panes.PopupRefused` propagates — the caller HOLDs the run."""
        kw = {}
        pending = self._unbriefed.pop(seat, None)
        if pending is not None:
            kw["handle"] = pending
        resume = self._resume_after.get(seat)      # KEPT until this pane is briefed (rework #3)
        if resume is not None:
            kw["resume_after"] = resume
        watch = self._settings_watch(seat)
        try:
            handle = panes.spawn_and_brief_role(seat, self.card, self.ctx, self.transport,
                                                briefing_for=briefing_fn, **kw)
        except panes.PopupRefused as exc:
            # PROGRESS (audit rework #4): the setup steps this pane TOOK before the stop move its
            # checkpoint — a later attempt (after a pop-up at the briefing, say) never retypes them
            done = getattr(exc, "setup_done", None)
            if done is not None:
                self._setup_progress(seat, done)
            popper = getattr(self.transport, "pop_answered", None)
            if popper is not None and exc.handle is not None:
                ans = popper(exc.handle.session_id)
                if ans and ans.get("answered"):
                    self._audit_answered_popups(seat, ans["answered"], str(ans.get("screen") or ""),
                                                pre_screen=str(ans.get("pre_screen") or ""))
            if watch is not None:              # a refused boot is compared too (audit, rework #1)
                watch(exc.handle, f"{runs.ROLE_TOKEN.get(seat, seat)} boot (refused at {exc.stage})")
            raise
        if handle is not None:
            if self._resume_after.pop(seat, None) is not None:    # set up and briefed: done
                self._save_setup_checkpoints()
            popper = getattr(self.transport, "pop_answered", None)
            if popper is not None:
                ans = popper(handle.session_id)
                if ans and ans.get("answered"):
                    self._audit_answered_popups(seat, ans["answered"], str(ans.get("screen") or ""),
                                                pre_screen=str(ans.get("pre_screen") or ""))
            if watch is not None:
                watch(handle)
        return handle

    def _settings_watch(self, seat: str):
        """A READ-ONLY settings fingerprint taken NOW (before ``seat``'s pane spawns), and the hook
        that compares against it once the pane has booted, run its setup and taken its briefing:
        an unexplained change is said in the run log, on the card and in the /train window. Only a
        REAL pane (a :class:`panes.LiveTransport`) can boot a CLI that writes settings."""
        if not isinstance(self.transport, panes.LiveTransport):
            return None
        runtimes = [str((v or {}).get("agent") or "")
                    for v in (self.card.get("loadout") or {}).values()]
        try:
            before = settings_drift.take(runtimes)
        except Exception:  # noqa: BLE001 — the alarm must never cost a spawn
            return None
        tok = runs.ROLE_TOKEN.get(seat, seat)

        def _after(handle, stage: str = "") -> None:
            lines = settings_drift.drift_lines(before, settings_drift.take(runtimes),
                                               stage=stage or f"{tok} boot + setup",
                                               cwds=[handle.cwd])
            for line in lines:
                self._audit(line)
            if lines:
                self._note_verdict(" · ".join(lines))
                _panel_error.record(kind="settings_drift", detail=" · ".join(lines), role=seat,
                                    runtime=handle.runtime, model="", run_id=self.ctx.run_id,
                                    lane=self.ctx.lane)
        return _after

    # ---- POP-UP GUARD: a pane showing a pop-up the train may not answer -------------------------
    def _popup_text(self, role: str, res: dict) -> str:
        """The refusal line for a send the pop-up guard refused on ``role``'s pane. When the box
        held the train's OWN text that the guard no longer counts as its own (card 2026-11-28),
        it says exactly that — never "a pop-up the suite does not recognise"."""
        seat = self._seat(role)
        tok = runs.ROLE_TOKEN.get(seat, seat)
        rec = res.get("popup") if isinstance(res.get("popup"), dict) else {}
        self._stop_what[seat] = _what_of(rec)
        self._stop_screen[seat] = str(res.get("screen_text") or "")
        if rec.get("own_text"):
            return (f"pop-up guard: the {tok} pane — the box holds the train's text, but the guard "
                    f"no longer counts it as the train's own: {rec['own_text']} — so its Enter was "
                    f"not pressed")
        return f"pop-up guard: the {tok} pane — {res.get('error') or 'a pop-up is showing'}"

    def _send_stopped(self, role: str, res, what: str) -> Optional[tuple]:
        """The outcome that stops a turn after a send on ``role``'s pane: the pop-up guard refused
        it (``("popup", text)``), or its text is PROVEN still in the pane's input box — NOT
        DELIVERED (``("not_delivered", text)``, card 2026-11-28). ``None``: carry on."""
        if not isinstance(res, dict):
            return None
        # a NOT DELIVERED comes FIRST (audit rework #3): its text reached the pane, so even when
        # the guard then refused its Enter it is the dedicated delivery hold, never an ENGINE ERROR
        lost = panes.undelivered(res)
        if lost is not None:
            seat = self._seat(role)
            self._stop_what[seat] = f"delivery:{what.split()[0]}"
            self._stop_screen[seat] = str(lost.get("screen") or res.get("screen_text") or "")
            self._stop_delivery[seat] = lost
            return ("not_delivered", panes.not_delivered_line(what, seat, lost))
        if res.get("popup"):
            rec = res.get("popup") if isinstance(res.get("popup"), dict) else {}
            if rec.get("state") == "unreadable" and not res.get("sent") and not res.get("typed"):
                # the screen could not be read before the FIRST write: nothing of the line went
                # in — the hold sends it by itself once the pane reads ready (card send-gate-
                # finish-the-train-s-own-send)
                self._stop_finish[self._seat(role)] = {
                    "cause": "resume", "why": str(res.get("error") or ""), "what": what}
            return ("popup", self._popup_text(role, res))
        return None

    def _popup_hold(self, line: str, *, step: str, grant: Optional[int] = None,
                    exc: Optional[panes.PopupRefused] = None) -> OperatorHold:
        """A HOLD for a pop-up met mid-run — the EXISTING operator HOLD (no second mechanism).

        The question names the pane, its role, the screen, and what to do: answer the pane by hand,
        then rule; the ruling resumes the run at ``step`` (its turn is re-sent, or its pane briefed).
        ``exc``: the refusal itself, when there is one — a :class:`panes.SetupStalled` says what to
        do about a setup step that stalled, which is NOT "answer the pop-up" (card
        "codex-model-step-blocked-by-pop-up-guard": clearing the box and ruling re-ran the same
        stalled `/model`, twice)."""
        idx = sensing.newest_entry_index(self._log()) if grant is None else grant
        tok = runs.ROLE_TOKEN.get(self._seat(step), step)
        seat = self._seat(step)
        fin = self._stop_finish.pop(seat, None) if exc is None else None
        how = (exc.remedy(self.slug, tok) if exc is not None
               else panes.popup_remedy(self.slug, tok, finish=fin))
        lost = panes.is_not_delivered(exc)
        if lost and isinstance(getattr(exc, "delivery", None), dict):
            fin = exc.delivery.get("finish")
        elif exc is not None and not lost:
            # a setup step / briefing whose FIRST write met an unreadable screen: nothing went in —
            # the hold sends it by itself once the pane reads ready (its timeout kept in the line)
            fin = getattr(exc, "finish", None)
        what = (f"delivery:{exc.kind}" if lost
                else getattr(exc, "log_what", "")             # a SendFailed: "send-failed"
                or (exc.view.what if exc is not None else self._stop_what.get(seat, "")))
        return OperatorHold(question=f"{line} — {how}", to=step, grant=idx, index=idx,
                            source="not_delivered" if lost else "popup", what=what,
                            pane=(exc.handle.session_id if exc is not None and exc.handle is not None
                                  else self.driver.pane_id(seat)),
                            screen=(exc.screen if exc is not None
                                    else self._stop_screen.get(seat, "")),
                            finish=dict(fin) if isinstance(fin, dict) else None)

    def _not_delivered_hold(self, line: str, *, step: str) -> OperatorHold:
        """The HOLD for a message PROVEN still in ``step``'s input box (card 2026-11-28)."""
        idx = sensing.newest_entry_index(self._log())
        tok = runs.ROLE_TOKEN.get(self._seat(step), step)
        seat = self._seat(step)
        lost = self._stop_delivery.pop(seat, None) or {}
        how = panes.not_delivered_remedy(self.slug, tok, lost, kind="turn")  # FROM the evidence
        fin = lost.get("finish") if isinstance(lost.get("finish"), dict) else None
        return OperatorHold(question=f"{line} — {how}",
                            to=step, grant=idx, index=idx, source="not_delivered",
                            what=self._stop_what.get(seat, "delivery"),
                            pane=self.driver.pane_id(seat), screen=self._stop_screen.get(seat, ""),
                            finish=dict(fin) if fin else None)

    # ---- HOLD: wait for the operator ------------------------------------------
    def _hold_for_operator(self, hold: OperatorHold) -> Optional[str]:
        """HOLD the run until the operator rules; return the role to resume at, or ``None``.

        The card goes (or stays) ⛔ with ``WAITING FOR OPERATOR: <question>``; run.json reads
        ``held`` with the hold record, which is what the status files and ``/api/train/state``
        show as the lane's ``held`` flag. NOTHING else happens to the run: its panes stay alive,
        this driver keeps its lane lock (so the lane departs nothing else), and the loop polls
        the log with NO turn timeout — a human may take hours. The only backstop is the
        existing operator-wait cap (``CREW_OPERATOR_WAIT_TIMEOUT_S``): a missed cap ends the run
        as a terminal block whose verdict says so. A ⏹ STOP ends it the same way."""
        tok = runs.ROLE_TOKEN.get(self._seat(hold.to), hold.to)
        if hold.source in ("popup", "not_delivered") and hold.quota is None:
            self._as_quota_hold(hold)        # a USED-UP quota on that pane: a WAIT, never an error
        engine_error = hold.source == "popup"
        not_delivered = hold.source == "not_delivered"
        quota_wait = hold.source == "quota"
        if engine_error or not_delivered or quota_wait:
            # SAFETY (audit rework #2): a pop-up hold's question quotes the pane's screen, and it
            # is persisted (run.json, the card, the run log) — credential-shaped values out first
            from common.redact import redact
            hold.question = redact(hold.question)
        # A pop-up refusal is the TRAIN failing to drive a pane — an ENGINE ERROR that needs a code
        # fix, never a HOLD (operator 2026-11-18: "HOLD is not correct, this is engine error, needs
        # code fix, manual operator needs to guide run to end"). HOLD is what a ROLE asks for in the
        # log (QUESTION: OPERATOR, the SU's blocker-hold). The wait is the same either way. A message
        # whose text stayed in the box is its own reason: NOT DELIVERED (card 2026-11-28).
        label = (ENGINE_ERROR_LABEL if engine_error
                 else NOT_DELIVERED_LABEL if not_delivered
                 else QUOTA_WAIT_LABEL if quota_wait else "WAITING FOR OPERATOR")
        self._mirror_block(f"{label}: {hold.question}")
        self.status = HELD
        record = {"question": hold.question, "to": hold.to, "grant": hold.grant,
                  "index": hold.index, "source": hold.source, "since": runs._now_iso()}
        if hold.finish:
            from common.redact import redact as _redact
            text = str(hold.finish.get("text") or "")
            record["finish"] = {"cause": hold.finish.get("cause"), "every_s": panes.FINISH_EVERY_S,
                                "kind": hold.finish.get("kind") or "",
                                "runtime": hold.finish.get("runtime") or "",
                                "pane": hold.pane or "", "spent": bool(hold.finish.get("spent")),
                                "text": text if text and _redact(text) == text else ""}
        if quota_wait:
            q = hold.quota
            record["quota"] = {"cli": q.cli, "kind": q.kind, "rule": q.rule,
                               "reset_at": q.reset_at, "resume_at": q.resume_at,
                               "auto": bool(getattr(q, "auto", True))}
        runs.set_hold(self.ctx.run_id, record, status=HELD)
        if engine_error or not_delivered or quota_wait:
            # THE POP-UP LOG: the hold, on the pane it is about, with the capture that stopped it
            # saved beside it (a fixture, as is) — a fresh read only when none was carried
            seat = self._seat(hold.to)
            self._popup_log(seat, hold.what or "unknown", "held", hold.question,
                            screen=(hold.screen or self._read_screen(seat)
                                    or self._read_pane(hold.pane) or None), dedupe=False,
                            save=True, pane=hold.pane)
        if quota_wait:
            self._audit(f"{label}: {hold.question}")
        elif not_delivered:
            self._audit(f"{label}: {hold.question} The run waits (panes alive, no turn timeout).")
        elif engine_error:
            self._audit(f"{label} — the train could not drive the {tok} pane. A train bug that "
                        f"needs a code fix, not a decision: the run waits (panes alive, no turn "
                        f"timeout) while you drive it by hand to its end. {hold.question}")
        else:
            self._audit(f"HOLD — the run WAITS FOR THE OPERATOR (panes alive, no turn timeout; "
                        f"the ruling goes to the {tok}): {hold.question}")
        start = self.clock()
        cap = config.CREW_OPERATOR_WAIT_TIMEOUT_S
        # FINISH THE TRAIN'S OWN SEND (card send-gate-finish-the-train-s-own-send): a hold the
        # gate's own failure caused looks at the pane every FINISH_EVERY_S and ends ITSELF when
        # the train may press its one Enter (or, nothing typed, send the line); a QUOTA WAIT
        # looks first at the reset time. A ruling and the operator-wait cap work as ever.
        next_look = start + panes.FINISH_EVERY_S if hold.finish else None
        if quota_wait:
            next_look = hold.quota.resume_at if getattr(hold.quota, "auto", True) else None
        while True:
            if self.abort_check():
                self._terminal_block(self._abort_verdict())
                return None
            rulings = sensing.operator_rulings_after(self._log(),
                                                     max(hold.grant, self._ruling_consumed))
            if rulings:
                return self._resume_from_ruling(hold, rulings)
            now = self.clock()
            if now - start >= cap:
                self._terminal_block(
                    f"{label} expired — no OPERATOR RULING within the {cap:.0f}s "
                    f"operator-wait cap, so the run ended blocked (rule, then `trainctl resume "
                    f"{self.slug}` continues it): {hold.question}")
                return None
            if next_look is not None and now >= next_look:
                resumed = self._end_hold_by_itself(hold, label)
                if resumed is not None:
                    return resumed
                spent = bool((hold.finish or {}).get("spent"))
                auto = not quota_wait or bool(getattr(hold.quota, "auto", True))
                next_look = (now + panes.FINISH_EVERY_S
                             if not spent and auto and (hold.finish or quota_wait) else None)
            self.sleep(config.CREW_POLL_S)

    def _rulings_now(self, hold: OperatorHold) -> list:
        """The operator rulings filed for ``hold`` and not yet consumed (re-read from the log)."""
        return sensing.operator_rulings_after(self._log(), max(hold.grant, self._ruling_consumed))

    def _resume_from_ruling(self, hold: OperatorHold, rulings: list, *,
                            entered: bool = False) -> str:
        """The operator ruled: ⛔ → 🚂, the run is ``running`` again, and the ruling — VERBATIM —
        rides the next turn prompt of the role the HOLD named. Returns that role.

        Rulings count from ``hold.grant`` (the blocker entry), so one written before the engine
        even prompted the judge — or between the HOLD and this poll — still counts. Every ruling
        since then is delivered (normally there is exactly one). After this the normal routing
        applies: a later SU NEEDS_FIX → CO, a PASS → ship, and a later blocker gets a normal
        adjudication turn (a HOLD never spends the run's one overrule).

        ``entered``: the ruling arrived while the train's OWN Enter for the hold's message was
        already going in (card send-gate-finish-the-train-s-own-send, audit rework #9) — that
        message is never typed again; the ruling goes to the role as its own message (a turn
        message) or rides its briefing / next step (a setup line, a briefing)."""
        tok = runs.ROLE_TOKEN.get(self._seat(hold.to), hold.to)
        text = " · ".join(r["text"] for r in rulings)
        last = rulings[-1]["index"]
        self._auto_return_if_blocked()                       # ⛔ → 🚂: the run continues
        self._note_verdict(f"OPERATOR RULING received — resumed at the {tok}: {text}")
        self.status = RUNNING
        record = runs.get_hold(self.ctx.run_id)
        record.update({"ruling_index": last, "resolved_at": runs._now_iso()})
        runs.set_hold(self.ctx.run_id, record, status=RUNNING)
        # An ENGINE ERROR's "question" is the guard's own screen dump: the role never needs it,
        # and pasted into its turn it made a turn too long for agy's box (run 2026-11-18_0048).
        on = ("on the hold while the train's own Enter for your message was going in (that "
              "message reached you; this is the ruling on its own)" if entered
              else "on the ENGINE ERROR (a train bug, now handled)" if hold.source == "popup"
              else "on the NOT DELIVERED hold (the train's message had stayed in your input box)"
              if hold.source == "not_delivered"
              else "on the QUOTA WAIT (your CLI's usage limit)" if hold.source == "quota"
              else f"on the HOLD ({hold.question})")
        self._notes[hold.to] = f"The OPERATOR ruled {on} — follow this ruling verbatim: {text}"
        self._grant_floor[hold.to] = last
        self._ruling_consumed = max(self._ruling_consumed, last)   # one ruling, ONE hold
        if entered:
            record.update({"entered_before_ruling": True})
            runs.set_hold(self.ctx.run_id, record, status=RUNNING)
            if hold.quota is not None:
                seat = self._seat(hold.to)
                self._quota_waited[seat] = (hold.quota.line,
                                            self._banner_count(seat, hold.quota.line))
            if str((hold.finish or {}).get("kind") or "turn") not in ("setup", "briefing"):
                # the TURN message went in: not typed again; the ruling is its own message, and
                # only what the role files AFTER it counts (it never saw the ruling before)
                self._finished_turn.add(hold.to)
                self._late_ruling.add(hold.to)
                self._grant_floor.pop(hold.to, None)
            self._audit(f"OPERATOR RULING received while the train's own Enter for its message on "
                        f"the {self._seat(hold.to)} pane was already going in — that message is "
                        f"not typed again; the ruling goes to the {tok} verbatim, as its own "
                        f"message")
            return hold.to
        self._audit(f"OPERATOR RULING received — the run resumes at the {tok} with the ruling "
                    f"verbatim")
        return hold.to

    # ---- the train ends a hold BY ITSELF (card send-gate-finish-the-train-s-own-send) ----------
    def _stamp_for(self, seat: str) -> dict:
        """The turn stamp a box may hold when the train's memory of its own line is gone: this
        run's id, this seat's role, and the train's own turn wording after it."""
        try:
            body = briefings.turn_body(seat, self.ctx)
        except Exception:  # noqa: BLE001 — no wording, no fallback (only the exact memory counts)
            body = None
        return {"system": "train", "id": self.ctx.run_id,
                "role": runs.ROLE_TOKEN.get(seat, seat), "bodies": (body,) if body else ()}

    def _runtime_of(self, seat: str) -> str:
        return str(((self.card.get("loadout") or {}).get(seat) or {}).get("agent") or "")

    def _end_hold_by_itself(self, hold: OperatorHold, label: str) -> Optional[str]:
        """One look at a hold the train may end by itself: a QUOTA WAIT past its reset, or the
        train's own send the gate could not finish. Returns the role to resume at, or ``None``
        (still held — the next look comes later, or only a ruling ends it)."""
        seat = self._seat(hold.to)
        tok = runs.ROLE_TOKEN.get(seat, seat)
        pane = hold.pane or self.driver.pane_id(seat)
        fin = hold.finish or {}
        q = hold.quota
        finish = getattr(self.driver, "finish_send", None)
        ready = getattr(self.driver, "pane_ready", None)
        if not pane or (finish is None and ready is None):
            return None                          # a driver with no pane access: rulings only
        runtime = str(fin.get("runtime") or self._runtime_of(seat))
        where = (f"quota back on the {seat} pane ({q.label(seat)})" if q is not None else "")
        if fin.get("spent"):
            return None      # its one Enter went in, unverified: PINNED for the operator's ruling
        if fin.get("cause") != "resume" and finish is not None:
            if hold.finish is None:
                hold.finish = {}
            def _commit() -> None:
                # A RULING WINS (audit rework #9): one filed while the train looked is honoured
                # BEFORE the one-shot is claimed — raising here writes nothing
                if self._rulings_now(hold):
                    raise _RulingFiled("an operator ruling was filed — it wins; no Enter")
                self._claim_finish(hold, True)
            submitted: dict = {}

            def _at_submit() -> None:
                # the hold's ONE Enter is being written: a result already in the log was filed
                # before the role could have read its message (audit rework #12)
                submitted["at"] = sensing.newest_entry_index(self._log())
            with actions.on_submit(_at_submit):
                res = finish(pane, text=fin.get("text") or None, runtime=runtime,
                             kind=str(fin.get("kind") or "message"), stamp=self._stamp_for(seat),
                             on_commit=_commit,
                             on_uncommit=lambda: self._claim_finish(hold, False))
            # …and AFTER it, whatever happened: a ruling filed during the final look, the commit
            # or the delivery check is never lost — if the Enter went in, the message is not
            # typed again and the ruling goes to the role on its own
            rulings = self._rulings_now(hold)
            if rulings:
                return self._resume_from_ruling(hold, rulings, entered=bool(res.get("pressed")))
            if res.get("pressed"):
                if res.get("delivered"):
                    said = (f"pressed Enter for the train's own message on the {seat} pane: the "
                            f"box held only the train's text, no pop-up")
                    self._audit(f"{where}: {said}" if where else said)
                    return self._resolved_by_itself(hold, finished=True,
                                                    submitted_at=submitted.get("at"))
                if hold.finish is None:
                    hold.finish = {}
                hold.finish["spent"] = True
                detail = (res.get("why") if res.get("state") == "unknown"
                          else res.get("line") or res.get("why"))
                said = (f"pressed Enter once for the train's own message on the {seat} pane, but "
                        f"the CLI did not show it took it ({detail}) — it is never pressed "
                        f"again; the run stays held for you")
                self._audit(said)
                self._mirror_block(f"{label}: {hold.question} · {said}")
                self._persist_finish(hold)
                return None
            if res.get("state") not in ("empty", "entered", "no-box") and not (
                    q is not None and res.get("state") == "popup"):
                if q is not None:
                    self._quota_waiting_note(hold, res.get("why"))
                return None                      # the conditions do not hold yet: look again
            # (a QUOTA WAIT over a pop-up goes on to the look below: a CATALOGUED one — Claude's
            # limit panel — gets its catalogue answer there, never a recovery Enter)
        # nothing of the train's line is in the box (a read that failed before the first write,
        # or a QUOTA WAIT whose role had stopped): the step goes on — its line is sent then
        if fin.get("cause") == "resume" or q is not None:
            if ready is None:
                return None
            ok, why, view = (tuple(ready(pane, runtime)) + (None,))[:3]
            if not ok:
                if q is not None and view is not None and getattr(view, "state", "") == "known" \
                        and view.entry is not None and view.entry.kind in popups.ANSWERABLE:
                    # a CATALOGUED pop-up (Claude's limit panel): answered by the catalogue — its
                    # own safe row, cursor verified — never by a recovery Enter; looked at again
                    self._answer_catalogued(hold, view)
                    return None
                if q is not None:
                    self._quota_waiting_note(hold, why)
                return None
            rulings = self._rulings_now(hold)
            if rulings:                          # a ruling filed during that look wins
                return self._resume_from_ruling(hold, rulings)
            said = (f"the {seat} pane reads again, shows no pop-up and its box is empty — the "
                    f"run goes on at the {tok}: its line is sent now")
            self._audit(f"{where}: {said}" if where else said)
            if q is not None:
                self._notes[hold.to] = ("Your CLI's usage limit has reset — carry on with your "
                                        "turn from where you stopped.")
            return self._resolved_by_itself(hold, finished=False)
        return None

    def _finish_on_resume(self, step: str, seat: str, pf: dict) -> Optional[tuple]:
        """A RESUMED run's outstanding self-finish, looked at before the step's turn is typed: the
        train's own line the last driver left in ``seat``'s box gets its ONE Enter now — unless it
        was already pressed (``spent``: never again), or the box no longer holds exactly it (an
        edit: nothing pressed; the turn's own send meets the guard as ever). A finished turn is not
        typed again; a ruling the resume carries still rides the next prompt. Returns a stop for
        ``_run_turn`` (an Enter that did not take: NOT DELIVERED, pinned) or ``None``."""
        finish = getattr(self.driver, "finish_send", None)
        pane = self.driver.pane_id(seat) or str(pf.get("pane") or "")
        if pf.get("spent") or finish is None or not pane:
            return None
        def _claim(spent: bool) -> None:
            record = runs.get_hold(self.ctx.run_id)
            record["finish"] = {**(record.get("finish") or {}), "spent": spent}
            runs.set_hold(self.ctx.run_id, record)
        submitted: dict = {}
        with actions.on_submit(
                lambda: submitted.__setitem__("at", sensing.newest_entry_index(self._log()))):
            res = finish(pane, text=pf.get("text") or None,
                         runtime=str(pf.get("runtime") or self._runtime_of(seat)),
                         kind=str(pf.get("kind") or "turn"), stamp=self._stamp_for(seat),
                         on_commit=lambda: _claim(True), on_uncommit=lambda: _claim(False))
        if not res.get("pressed"):
            return None
        if res.get("delivered"):
            if submitted.get("at") is not None:
                # the turn's entries count from this SUBMISSION (audit rework #12)
                self._resume_submitted[step] = submitted["at"]
            self._audit(f"pressed Enter for the train's own message on the {seat} pane: the box "
                        f"held only the train's text, no pop-up (left there before the resume)")
            if not self._notes.get(step):
                self._finished_turn.add(step)       # the role is on it — not typed again
            return None
        lost = dict(res.get("delivery") or {"delivered": False, "state": res.get("state"),
                                             "why": res.get("why"), "line": res.get("line")})
        lost["finish"] = {**pf, "spent": True}
        self._stop_what[seat] = "delivery:turn"
        self._stop_delivery[seat] = lost
        return ("not_delivered", panes.not_delivered_line("turn message", seat, lost))

    def _claim_finish(self, hold: OperatorHold, spent: bool) -> None:
        """The hold's ONE-SHOT, claimed (``spent``) right BEFORE its Enter is written and kept in
        run.json — a driver that dies between the write and its record never presses again — or
        given back after a write PROVEN to have written nothing. Raises if it cannot be kept: no
        claim, no Enter."""
        hold.finish = {**(hold.finish or {}), "spent": spent}
        record = runs.get_hold(self.ctx.run_id)
        record["finish"] = {**(record.get("finish") or {}), "spent": spent}
        runs.set_hold(self.ctx.run_id, record)
        if spent and not (runs.get_hold(self.ctx.run_id).get("finish") or {}).get("spent"):
            raise RuntimeError("the claim did not reach run.json")

    def _persist_finish(self, hold: OperatorHold) -> None:
        """Keep what the hold may still FINISH BY ITSELF in run.json (its hold record): the cause,
        the train's own text (only when it carries no credential-shaped value), its kind, CLI and
        pane, and whether its ONE Enter was already pressed (``spent``) — a resumed driver goes on
        from there and never presses twice."""
        fin = dict(hold.finish or {})
        try:
            from common.redact import redact
            text = str(fin.get("text") or "")
            record = runs.get_hold(self.ctx.run_id)
            record["finish"] = {
                "cause": fin.get("cause"), "every_s": panes.FINISH_EVERY_S,
                "kind": fin.get("kind") or "", "runtime": fin.get("runtime") or "",
                "pane": hold.pane or "", "spent": bool(fin.get("spent")),
                "text": text if text and redact(text) == text else "",
            }
            runs.set_hold(self.ctx.run_id, record)
        except Exception:  # noqa: BLE001 — bookkeeping is never worth a held run
            pass

    def _answer_catalogued(self, hold: OperatorHold, view) -> None:
        """Answer the CATALOGUED pop-up ``view`` on the hold's pane through the catalogue answerer
        (``LiveDriver.answer_popup``: its own safe row, read fresh, cursor verified) — one line in
        the run log. A driver without one leaves it for the operator."""
        seat = self._seat(hold.to)
        answer = getattr(self.driver, "answer_popup", None)
        if answer is None:
            self._quota_waiting_note(hold, f"pop-up: {view.describe()}")
            return
        try:
            res = answer(seat, view)
        except Exception as exc:  # noqa: BLE001
            res = {"ok": False, "error": repr(exc)}
        said = ("answered" if res.get("ok") else "could not answer") + \
            f" {view.describe()} with '{view.entry.answer}' on the {seat} pane"
        self._audit(f"{QUOTA_WAIT_LABEL}: {said}" + (f" ({res.get('error')})"
                                                      if not res.get("ok") else ""))

    def _quota_waiting_note(self, hold: OperatorHold, why) -> None:
        """One run-log line, once per QUOTA WAIT, when its reset has passed but the train cannot
        go on by itself yet (a pop-up, other text in the box, an unreadable screen)."""
        if getattr(hold, "_quota_noted", False):
            return
        hold._quota_noted = True
        seat = self._seat(hold.to)
        self._audit(f"{QUOTA_WAIT_LABEL}: the reset time has passed, but the {seat} pane cannot "
                    f"take the train's line yet ({why}) — the train looks again every "
                    f"{int(panes.FINISH_EVERY_S)} s; a ruling still works")

    def _resolved_by_itself(self, hold: OperatorHold, *, finished: bool,
                            submitted_at: Optional[int] = None) -> str:
        """End ``hold`` as a ruling "continue" would — the train did it itself: ⛔ → 🚂, the run
        is ``running``, and no operator note rides the next turn. ``finished``: the hold's turn
        message was DELIVERED by the train's own Enter — it is not typed again."""
        self._auto_return_if_blocked()
        self.status = RUNNING
        record = runs.get_hold(self.ctx.run_id)
        record.update({"resolved_at": runs._now_iso(), "resolved_by": "the train itself"})
        runs.set_hold(self.ctx.run_id, record, status=RUNNING)
        seat = self._seat(hold.to)
        if hold.quota is not None:
            q = hold.quota
            self._quota_waited[seat] = (q.line, self._banner_count(seat, q.line))
        kind = str((hold.finish or {}).get("kind") or "turn")
        if finished and kind not in ("setup", "briefing"):
            # a TURN message (or a nudge riding one) went in: the role is on it — its turn is not
            # typed again, and its entries count from the hold (a briefing's pane already counts
            # as briefed; a setup step goes on with the steps after it, as after a ruling)
            self._finished_turn.add(hold.to)
            if submitted_at is not None:
                # its entries count from its SUBMISSION (audit rework #12): the instant the
                # train's own Enter went to ptyd — never from the hold, while the message still
                # sat unsent in the box
                self._grant_floor[hold.to] = submitted_at
            else:
                self._grant_floor[hold.to] = min(hold.grant,
                                                 self._grant_floor.get(hold.to, hold.grant))
        return hold.to

    # ---- A USED-UP QUOTA: a WAIT, never an ENGINE ERROR (card send-gate-finish-the-train-s-own-send)
    def _banner_count(self, seat: str, line: str) -> int:
        screen = self._poll_screen.get(seat) or self._read_screen(seat)
        return popups.flat(screen).count(popups.flat(line)) if line else 0

    def _quota_of(self, seat: str, screen: Optional[str] = None):
        """The NEW used-up quota on ``seat``'s pane (:func:`conveyor_engine.quota.used_up_quota`),
        or ``None`` — a banner the train already waited out, still on screen, is not new."""
        screen = screen if screen is not None else self._read_screen(seat)
        if not screen:
            return None
        try:
            q = quota.used_up_quota(screen, self._runtime_of(seat), now=self.clock(),
                                    attempt=self._quota_attempts.get(seat, 0))
        except Exception:  # noqa: BLE001 — a rule file that cannot be read is no quota
            return None
        if q is None:
            return None
        seen = self._quota_waited.get(seat)
        if seen is not None and seen[0] == q.line and \
                popups.flat(screen).count(popups.flat(q.line)) <= seen[1]:
            return None
        return q

    def _quota_hold(self, q, *, step: str, screen: str = "") -> OperatorHold:
        """The QUOTA WAIT for ``step``'s seat: ``codex on the AU pane, usage limit, resets at
        19:35``, what the train does at the reset, and that a ruling still works."""
        seat = self._seat(step)
        tok = runs.ROLE_TOKEN.get(seat, seat)
        if q.auto and not q.from_reset:
            self._quota_attempts[seat] = self._quota_attempts.get(seat, 0) + 1
        at = time.strftime("%H:%M", time.localtime(q.resume_at))
        idx = sensing.newest_entry_index(self._log())
        if not q.auto:
            question = (f"{q.label(seat)} — {q.line} — the CLI is out of quota and its limit rule "
                        f"stops for a person ({q.note or 'no reset the train can wait for'}): the "
                        f"run stays held (panes alive, no turn timeout) and goes on only when you "
                        f"rule: `trainctl rule {self.slug} \"continue\"`.")
            return OperatorHold(question=question, to=step, grant=idx, index=idx, source="quota",
                                what=f"quota:{q.rule}", pane=self.driver.pane_id(seat),
                                screen=screen, quota=q)
        question = (f"{q.label(seat)} — {q.line} — the run waits (panes alive, no turn timeout) "
                    f"and goes on by itself at {at}: it presses Enter once on the train's own "
                    f"message if that is what the {seat} box holds, or sends the {tok}'s turn "
                    f"message again if the box is empty — with the usual pop-up checks first. "
                    f"You may rule at any time: `trainctl rule {self.slug} \"continue\"`.")
        return OperatorHold(question=question, to=step, grant=idx, index=idx, source="quota",
                            what=f"quota:{q.rule}", pane=self.driver.pane_id(seat),
                            screen=screen, quota=q)

    def _as_quota_hold(self, hold: OperatorHold) -> None:
        """A pop-up / NOT DELIVERED hold whose pane shows a USED-UP quota becomes a QUOTA WAIT
        (in place): the guard's refusal there is the CLI out of quota, not a train bug. What the
        hold could finish by itself is kept — at the reset it is the first thing tried."""
        seat = self._seat(hold.to)
        screen = self._read_screen(seat) or hold.screen
        q = self._quota_of(seat, screen)
        if q is None:
            return
        qh = self._quota_hold(q, step=hold.to, screen=screen)
        hold.question, hold.source, hold.what, hold.quota = (qh.question, "quota", qh.what, q)
        hold.screen = screen or hold.screen

    def _quota_now(self, role: str):
        """A NEW used-up quota on ``role``'s pane, read off the screen the turn loop's pop-up read
        just took (or a fresh read)."""
        screen = self._poll_screen.pop(role, None)
        if screen is None:
            screen = self._read_screen(role)
        if not screen:
            return None
        view = popups.detect(screen, self._runtime_of(role))
        if view.showing and not view.draft:
            return None     # a pop-up first: the turn loop answers a catalogued one (Claude's
            #                 limit panel: "Stop and wait"), holds on any other — never a wait over it
        return self._quota_of(role, screen)

    # ---- T4a: SU blocker adjudication ----------------------------------------
    def _settle_blocker(self, blocker: Optional[dict] = None, *,
                        pending: Optional[dict] = None) -> Optional[int]:
        """Adjudicate a blocker to its end: the next pipeline index, or ``None`` (terminal).

        A hold the ADJUDICATION itself meets (a pop-up, a NOT DELIVERED, the judge's boot) keeps it
        PENDING — in memory and in run.json (:func:`runs.set_pending_adjudication`) — and after the
        operator's ruling it resumes that same adjudication: waiting for the judge if its prompt
        (and its follow-up nudge) were typed, never typing them again (audit reworks #4, #5).
        ``pending``: a restored one (a resumed run)."""
        if pending is not None:
            ruling = self._adjudicate_blocker(pending["blocker"],
                                              prompted=bool(pending.get("prompted")),
                                              nudged=bool(pending.get("nudged")))
        else:
            ruling = self._adjudicate_blocker(blocker)
        while (isinstance(ruling, OperatorHold) and ruling.source != "adjudication"
               and self._pending_adjudication is not None):
            if self._hold_for_operator(ruling) is None:
                return None                                  # terminal ⛔ (cap / ⏹ STOP)
            pend = self._pending_adjudication                # still persisted while it runs
            ruling = self._adjudicate_blocker(pend["blocker"], prompted=bool(pend.get("prompted")),
                                              nudged=bool(pend.get("nudged")))
        if not (ruling is None and self.abort_check()):
            # it has an outcome now — a ⏹ STOP is no outcome: the pending adjudication stays
            # in run.json and a `trainctl resume` goes back to it (audit rework #5)
            self._set_pending_adjudication(None)
        if ruling is None:
            return None                                      # terminal ⛔ (REAL / fail-safe)
        if isinstance(ruling, OperatorHold):                 # HOLD: real, but the operator can clear it
            resume_at = self._hold_for_operator(ruling)
            if resume_at is None:
                return None                                  # terminal ⛔ (cap / ⏹ STOP)
            self._coder_trigger = None
            return ORDER.index(resume_at)
        self._notes["CO"] = (f"A blocker was OVERRULED by the supervisor — "
                             f"follow this ruling: {ruling}")
        self._coder_trigger = None
        return _CO_INDEX                                     # the pipeline continues from CO

    def _set_pending_adjudication(self, record: Optional[dict]) -> None:
        """Keep (or clear) the pending adjudication — in memory and in run.json."""
        self._pending_adjudication = dict(record) if record else None
        try:
            runs.set_pending_adjudication(self.ctx.run_id, record or {})
        except Exception:  # noqa: BLE001 — bookkeeping is never worth a failed run
            pass

    def _adjudication_stopped(self, r, blocker: dict, what: str, *,
                              prompted: bool = False) -> Optional[OperatorHold]:
        """The HOLD a send of the adjudication turn stops on (``None``: carry on): a NOT DELIVERED
        (its text was typed — the ruling resumes the WAIT, never retypes it) or a pop-up refusal
        (nothing typed — the ruling re-sends the prompt). Either way the adjudication is kept
        PENDING (:attr:`_pending_adjudication`) and resumed after the ruling."""
        stopped = self._send_stopped("SU", r, what)
        if stopped is None:
            return None
        kind, text = stopped
        typed = kind == "not_delivered"
        self._set_pending_adjudication({
            "blocker": blocker,
            # the adjudication prompt was typed (now, or earlier)
            "prompted": prompted or (typed and what != "message"),
            # the FOLLOW-UP nudge was typed: never issued again after the ruling (rework #5)
            "nudged": what == "message" and typed})
        line = f"{text} · the blocker awaiting adjudication: {blocker['text']}"
        # The HOLD's ruling floor is the log as it is NOW (never the blocker's index): only a NEW
        # OPERATOR RULING releases it — one ruling never releases two holds (audit rework #5). The
        # judge's adjudication is still read from the blocker on (``_adjudicate_blocker``).
        if typed:
            return self._not_delivered_hold(line, step="SU")
        return self._popup_hold(line, step="SU")

    def _adjudicate_blocker(self, blocker: dict, *, prompted: bool = False,
                            nudged: bool = False):
        """ONE gated SU adjudication turn on a real ``BLOCKER:`` (the overrule lever).

        ``blocker`` is ``{"index", "text"}`` from :func:`sensing.scan_blocker_entry` —
        the INDEX is the adjudication grant (T4a.2): rulings count from the blocker entry
        onward, so an eager SU that ruled BEFORE this prompt is seen immediately instead
        of the engine waiting forever for a duplicate (live race, run 2026-07-06_0002).

        Mirrors the blocker onto the card first (⛔ while the SU judges — same board state
        the old terminal path showed), prompts SU with the blocker text + exactly the two
        ruling commands, then parses ONE leading-token outcome. ``prompted``: the adjudication
        prompt was already TYPED (a NOT DELIVERED hold the operator resolved by hand) — never
        typed again, the judge's ruling is simply waited for (card 2026-11-28, audit rework #4):

        * ``ADJUDICATION: REAL`` → terminal: :meth:`_terminal_block` runs (today's behavior,
          with SU's why appended to the card verdict); returns ``None``.
        * ``ADJUDICATION: OVERRULED`` → ``transitions.auto_return`` (⛔→🚂); returns the SU
          entry text VERBATIM for the resuming CO prompt. Sets :attr:`overruled` — MAX ONE
          per run; any later blocker goes terminal with no second adjudication.
        * ``ADJUDICATION: HOLD`` → returns an :class:`OperatorHold` (the card stays ⛔) for
          :meth:`_hold_for_operator`. It does NOT spend the overrule: a later blocker after a
          resumed HOLD gets a normal adjudication turn again.

        Fail-safe (the lever can only SAVE runs, never hang them): a spent overrule, SU pane
        gone, a failed nudge, an abort, or the turn timeout with no parseable ruling all end
        exactly as today — terminal blocked, ``None`` returned. An SU entry that is NOT a
        ruling gets ONE re-nudge, then only the timeout decides."""
        blocker_text = blocker["text"]
        if self.overruled:
            self._terminal_block(f"second blocker after an overrule — terminal, "
                                 f"no second adjudication: {blocker_text}")
            return None
        self._mirror_block(blocker_text)                     # card ⛔ while the SU judges
        self._audit("blocker raised — running the SU adjudication turn (card ⛔ while judging)")
        if not self.driver.pane_exists("SU"):
            # LAZY-SPAWN THE JUDGE (live gap, run 2026-07-12_0003): under lazy spawning the SU
            # pane does not exist before its first pipeline turn, so a blocker raised from the
            # CO/AU seats found no judge and the fail-safe ended the run TERMINALLY — the
            # overrule lever could never fire for early blockers, which are exactly the runs
            # that need it most (0003's circular-gate blocker died unheard). Spawn + join the
            # SU here the same way the pipeline does at its turn. The explicit adjudication
            # prompt below carries the task, so the role is never left in _fresh_spawn.
            spawned = False
            if self.abort_check():                           # ⏹ STOP while ⛔: no judge to boot
                self._terminal_block(self._abort_verdict())
                return None
            if "SU" not in self.pane_handles and self.transport is not None:
                self._audit("lazy-spawning pane for SU (adjudication judge)...")
                briefing_fn = briefings.briefing_pointer_fn(self.ctx)
                try:
                    handle = self._spawn_and_brief("SU", briefing_fn)
                except panes.PopupRefused as exc:            # the judge's pane met a pop-up: HOLD
                    if panes.is_not_delivered(exc):
                        self._undelivered_pane("SU", exc)    # the SAME checkpoint rule as every seat
                    else:
                        self._unbriefed["SU"] = exc.handle
                        self._save_setup_checkpoints()
                    # the adjudication is PENDING across the ruling: it resumes, never dropped;
                    # the hold needs a NEW ruling (its floor is the log now — rework #5)
                    self._set_pending_adjudication({"blocker": blocker, "prompted": False,
                                                    "nudged": False})
                    return self._popup_hold(f"{exc.line()} · the blocker awaiting adjudication: "
                                            f"{blocker_text}", step="SU", exc=exc)
                if handle is not None:
                    self.pane_handles["SU"] = handle
                    if hasattr(self.driver, "handles"):
                        self.driver.handles["SU"] = handle
                    runs.set_panes(self.ctx.run_id,
                                   {r: h.session_id for r, h in self.pane_handles.items()})
                    runs.reopen_pane(self.ctx.run_id, "SU")
                    if self._rejoin_after is not None:       # RESUME: the new judge joins afresh
                        self._fresh_spawn.add("SU")
                    spawned = self._wait_role_aboard("SU")
            if not spawned:
                # fail-safe: judge truly unavailable (after a ⏹ STOP, _terminal_block keeps the
                # STOP's verdict instead of the blocker's)
                self._terminal_block(blocker_text)
                return None
            self._fresh_spawn.discard("SU")                  # adjudication IS its first turn
            # a NEW judge pane never saw what an earlier pane was typed (a resumed run whose SU
            # pane is gone): its prompt goes out, and its follow-up may (audit rework #5)
            prompted = nudged = False
        pane = self.driver.pane_id("SU")
        self._fresh_spawn.discard("SU")                      # the adjudication IS its turn
        grant = blocker["index"]                             # T4a.2: rulings count FROM the blocker
        if not prompted:
            r = self._nudge_when_settled("SU", pane,         # T4a.1: judge may be mid-thought too
                                         briefings.adjudication_prompt(self.ctx, blocker_text))
            # WAS IT DELIVERED? The same evidence-aware handling as every turn (audit rework #4):
            # a NOT DELIVERED is its own hold, a pop-up refusal the ENGINE ERROR — and either way
            # the adjudication stays PENDING across the ruling.
            held = self._adjudication_stopped(r, blocker, "adjudication prompt")
            if held is not None:
                return held
            if not r.get("ok"):
                self._terminal_block(blocker_text)           # fail-safe: judge unreachable
                return None
            # delivered: PENDING until the judge rules (a driver that dies now resumes the wait)
            self._set_pending_adjudication({"blocker": blocker, "prompted": True,
                                            "nudged": False})
        tail_fp = self._tail_fp("SU")    # TAIL-CHANGE ACTIVITY GUARD: a busy judge (opencode
                                         # 'thinking') must not count toward the adjudication idle
                                         # timeout — a changing tail keeps its turn alive.
        tail_changed_t: Optional[float] = None    # clock of the LAST tail change (None = never)
        proc_busy_t: Optional[float] = None       # clock of the LAST positive process reading
        timer = sensing.IdleTimer(self.clock(), idle_s=config.CREW_TURN_IDLE_TIMEOUT_S,
                                  hard_s=config.CREW_TURN_TIMEOUT_S)
        while True:
            if self.abort_check():
                self._terminal_block(self._abort_verdict())
                return None
            now = self.clock()
            done, _pstate = self.sensor.is_done_with_turn(pane, now)
            if tail_fp is not None:
                cur_fp = self._tail_fp("SU")
                if cur_fp is not None and cur_fp != tail_fp:
                    tail_fp = cur_fp
                    tail_changed_t = now
            if self._proc_busy("SU"):
                proc_busy_t = now
            # RECENTLY-alive, not changed-this-poll (see _TAIL_LIVENESS_S): a judge whose spinner
            # repeats a frame must not read as frozen and lose its adjudication turn.
            tail_alive = (tail_changed_t is not None
                          and (now - tail_changed_t) < _TAIL_LIVENESS_S)
            # ...and a judge that goes to the repo to CHECK the blocker (running the suite, a build)
            # sits behind the same static tool box the coder did — its process tree keeps its
            # adjudication turn alive too, or the fail-safe would terminally block a run whose judge
            # was mid-verification (run 2026-07-13_0002). Windowed, like the tail and the turn loop.
            proc_alive = (proc_busy_t is not None
                          and (now - proc_busy_t) < _PROC_LIVENESS_S)
            timer.mark(now, active=(not done) or tail_alive or proc_alive)
            adj = sensing.scan_adjudication(self._log(), grant)
            if adj is not None:
                if adj["kind"] == "HOLD":                    # real, but an operator ruling clears it
                    return OperatorHold(question=sensing.hold_question(adj["text"]),
                                        to=sensing.hold_target(adj["text"]), grant=grant,
                                        index=adj["index"], source="adjudication")
                if adj["kind"] == "OVERRULED":
                    self.overruled = True                    # the one overrule is now spent
                    self._auto_return_if_blocked()           # ⛔ → 🚂: the run continues
                    self._audit(f"SU overruled the blocker — resuming from the coder with "
                                f"the ruling: {adj['text']}")
                    return adj["text"]
                # Half the card's cap for the blocker, so a huge BLOCKER line can never push the
                # SU's ruling off the card (the full text of both stays in log.md).
                head = train_store.clip_verdict(blocker_text, train_store.MAX_TEXT_LEN // 2)
                self._terminal_block(f"{head} — SU adjudicated: {adj['text']}")
                return None
            if not self.driver.pane_exists("SU"):
                self._terminal_block(blocker_text)           # fail-safe: judge vanished mid-turn
                return None
            ne = sensing.newest_entry_after(self._log(), grant,
                                            roles=frozenset({runs.ROLE_TOKEN["SU"]}))
            if ne is not None and not nudged:                # SU replied, but not a ruling
                nudged = True
                su = role_command(self.ctx.run_dir, runs.ROLE_TOKEN["SU"])
                rn = self._nudge(
                    "SU",
                    f"Adjudicate now with EXACTLY ONE command: `{su} "
                    f"blocker-real \"<why>\"` OR `{su} "
                    f"blocker-overruled \"<ruling>\"` OR `{su} "
                    f"blocker-hold [--to CO|SU] \"<what the operator must decide>\"` "
                    f"— nothing else parses.{long_text_hint()}")
                held = self._adjudication_stopped(rn, blocker, "message", prompted=True)
                if held is not None:
                    return held
                self._set_pending_adjudication({"blocker": blocker, "prompted": True,
                                                "nudged": True})
            if timer.expired(now):
                self._terminal_block(f"SU adjudication timeout — {blocker_text}")
                return None
            self.sleep(config.CREW_POLL_S)
