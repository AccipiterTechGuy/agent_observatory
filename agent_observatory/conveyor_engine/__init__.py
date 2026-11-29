"""conveyor_engine — the Crew Train's departure engine (phase T2).

The board's WRITE surface is ``train_store`` (``train_store.py`` + ``train/`` data);
this package is the ENGINE that DRIVES that one store — it picks the next card off
🚉 ON RAILS, drives it through 🚂 IN PROGRESS ⇄ ⛔ BLOCKED, and lands it in
✅ SHIPPED. There is no second store and no second truth: every status change goes
THROUGH ``train_store``'s public ``move_card`` / ``update_card`` API.

⚖ SEPARATION CONTRACT (CREW_TRAIN_PLAN.md, the law of every phase): this package
NEVER imports ``crew`` or ``crew.*``. Later bites COPY-adapt the proven pieces of
``crew/engine_a.py`` into their own modules here; they never reach into the crew
package, so a ``crew/`` refactor can never break the train and vice versa. A permanent AST
guard (``tests/test_conveyor_separation.py``) enforces it structurally.

IMPORT CONVENTION (no new bootstrap): the package and its sibling ``train_store`` are
both resolved off the agent_observatory package root already on ``sys.path`` — exactly
the convention the test suite (``tests/conftest.py``) and ``app.py`` use to
``import train_store``. This package invents no path math of its own; submodules just
``import train_store``.

T2a is PURE LOGIC, ZERO PANES: the card :mod:`picker` (🎫 track-skip + loud departure
preconditions), the read-only :mod:`repo_probe` classifier, and the engine-owned status
:mod:`transitions`.

T2b (the engine's HANDS) adds the pane-touching surfaces behind a transport seam, all
COPY-adapted from the proven ``crew/`` pieces (never imported): :mod:`workspace` (the
``.train-worktrees/<run_id>`` worktree + git-init departure), :mod:`runs` (the
``train_runs/<id>/`` run dir + ``log.md`` + ``bin/<role>`` scripts + ``run.json``), and
:mod:`panes` (``LiveTransport`` / ``DryRunTransport`` + :func:`depart_panes` — spawn →
SETUP SEQUENCE → brief). A ``DryRunTransport`` makes a whole departure testable without
spawning a single LLM.

T2c is the BRAIN — ``crew/engine_a.py``'s turn loop copy-adapted and stripped to the train's
one fixed pipeline: :mod:`sensing` (IdleTimer + a per-run ConveyorSensor + log readers),
:mod:`briefings` (CO/AU adapted + SU rendered VERBATIM from ``conveyor_engine/templates/SU_BRIEFING_TEMPLATE.md``),
:mod:`settings` (the ``crew_train.supervisor_merges`` toggle, default OFF), and :mod:`loop`
(the ``ConveyorLoop`` — ``CO → AU ⇄ CO → SU``, ⛔ mirror + auto-return, operator-pause
self-heal, SU PASS → ship). ``python -m conveyor_engine --once`` runs one departure DRY-RUN by
default, ``--live`` for real.

T3 makes the conveyor drive ITSELF: :mod:`runlock` (one live departure across ALL drivers —
the loop_engine double-drive lesson), :mod:`departure` (the shared ``depart_and_run`` a human
``--live`` invocation and the autofeed task both run through, so they can never diverge),
:mod:`autofeed` (the ``app.py``-lifespan supervisor loop — toggle-armed via
``settings.autofeed_enabled``, default OFF — that notices 🚉 ON RAILS cards and departs them
by itself, plus the startup orphan sweep for a card left ``in_progress`` by a crashed
observatory), and :mod:`status` (``train_status.json`` — the machine door a supervisor AI
polls instead of shelling out on a timer).
"""
from __future__ import annotations

from . import branch_janitor, briefings, preflight, runlock, runs, sensing, settings, status, workspace
from .autofeed import AutofeedState, autofeed_loop, tick_once as autofeed_tick_once
from .briefings import bootstrap_pointer, turn_prompt, write_briefings
from .departure import depart_and_run
from .preflight import PreflightResult, check_departure
from .loop import ConveyorLoop, LiveDriver, RunContext, extract_merge_hash
from .panes import (
    DryRunTransport,
    LiveTransport,
    PaneHandle,
    autoclose_shipped_panes,
    depart_panes,
    launch_sequence_line,
    resolve_setup_lines,
    sweep_shipped_panes,
)
from .picker import pick_next
from .repo_probe import classify
from .settings import (
    autoclose_delay_minutes,
    autoclose_panes_enabled,
    autofeed_enabled,
    merge_on_pass_enabled,
    push_effective,
    push_on_merge_enabled,
    supervisor_merges_enabled,
)
from .transitions import ConveyorError, auto_return, block, depart, ship

__all__ = [
    # T2a — pure logic
    "pick_next",
    "classify",
    "ConveyorError",
    "depart",
    "block",
    "auto_return",
    "ship",
    # T2b — the hands (worktree / run dirs / transport seam)
    "workspace",
    "runs",
    "branch_janitor",
    "DryRunTransport",
    "LiveTransport",
    "PaneHandle",
    "depart_panes",
    "resolve_setup_lines",
    "launch_sequence_line",
    "autoclose_shipped_panes",
    "sweep_shipped_panes",
    # T2c — the brain (loop + briefings + sensing + toggle)
    "sensing",
    "briefings",
    "settings",
    "ConveyorLoop",
    "LiveDriver",
    "RunContext",
    "extract_merge_hash",
    "supervisor_merges_enabled",
    "merge_on_pass_enabled",
    "push_on_merge_enabled",
    "push_effective",
    "autoclose_panes_enabled",
    "autoclose_delay_minutes",
    "write_briefings",
    "bootstrap_pointer",
    "turn_prompt",
    # T3 — the engine drives itself (run lock + shared departure + autofeed + status door)
    "runlock",
    "depart_and_run",
    "autofeed_loop",
    "AutofeedState",
    "autofeed_tick_once",
    "autofeed_enabled",
    "status",
    # the departure PRE-FLIGHT (absorb a codex update before any role pane spawns)
    "preflight",
    "check_departure",
    "PreflightResult",
]
