"""calibration/orchestrator.py — one agent in, one stored CalibrationResult out.

Split out of the single-file ``calibration.py`` (2026-07-18): the thin layer that owns the SCRATCH
PANE LIFECYCLE (spawn in a stable tmp cwd, wait ready, dismiss the trust menu, run that CLI's probe,
force-close only its own pane) and the WRITE decision — the stale-list guard: a parse failure stores
NOTHING and the old lists survive.

Everything it orchestrates lives next door: the probes in
:mod:`conveyor_engine.calibration.probes`, the result type in
:mod:`conveyor_engine.calibration.result`.
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

import train_store
from observatory import config

from .. import panel_error_antigravity as panel_error, panes
from .probes import _PANE_PROBES, _dismiss_trust_prompt
from .result import CalibrationResult, _now_iso
from .guard import DegradedScreen, GuardedTransport, result_refusal


# ============================================================ the orchestrator
def scratch_path() -> str:
    """Where :func:`_scratch_dir` lives, without creating it (readers just compare a pane's cwd)."""
    return os.environ.get("OBSERVATORY_TRAIN_CALIBRATION_TMP") \
        or str(Path(tempfile.gettempdir()) / "train-calibration-scratch")


def _scratch_dir() -> str:
    """The cwd for a scratch pane — a tmp dir, NEVER a repo (T-rule), and a STABLE one.

    Stable, not a fresh ``mkdtemp`` per run, because of what accepting a trust prompt COSTS (tester,
    live 2026-07-11): saying "yes, I trust this directory" makes codex append
    ``[projects."<cwd>"] trust_level = "trusted"`` to the operator's REAL ``~/.codex/config.toml``.
    That write is unavoidable — it is the CLI's own bookkeeping, and codex persists the entry even
    when the trust is pre-set on the command line — but a NEW random tmp dir per calibration made it
    UNBOUNDED: every run left one more junk entry in a file the operator actually uses. One stable
    dir means at most ONE such entry, ever, and every later run finds the folder already trusted (so
    the trust menu stops appearing at all).

    Nothing is stored in this dir — it is a cwd, not a workspace — so sharing it across probes and
    runs is safe. ``OBSERVATORY_TRAIN_CALIBRATION_TMP`` overrides it (tests point it at tmp_path).
    """
    base = scratch_path()
    Path(base).mkdir(parents=True, exist_ok=True)
    return base


def calibrate(agent: str, *, transport=None, store: bool = True) -> CalibrationResult:
    """Calibrate ONE agent's ``/model`` + ``/effort`` switch surface. Stores on success (``store``).

    Every agent spawns a SCRATCH pane (cwd = a stable tmp dir, never a repo), waits boot-ready, dismisses
    whatever trust menu that CLI boots into, runs that CLI's own probe, and CLOSES the pane (a
    targeted force-DELETE of only its own pane — zero leaks). On a parse failure NOTHING is stored
    (the old list survives); the result carries the error + the raw capture as evidence.
    """
    agent = str(agent or "").strip().lower()
    if agent not in train_store.VALID_AGENTS:
        return CalibrationResult(agent=agent, error=f"unknown agent: {agent!r}")

    result = _calibrate_via_pane(agent, transport=transport)

    # A successful parse is insufficient: an authentication/error frame or the
    # wholesale disappearance of a previously observed axis must never erase it.
    previous = train_store.read_agent_config().get("agents", {}).get(agent, {})
    refusal = result_refusal(result, previous)
    if refusal:
        result.error = refusal

    # calibrated_at is a SUCCESS stamp — only an ok probe earns one, so an honest-error no-op
    # A parse failure never looks like it calibrated.
    if result.ok:
        result.calibrated_at = _now_iso()
        if store:
            try:
                train_store.write_agent_calibration(
                    agent,
                    # the CATALOG is stored verbatim — never scrubbed, or an id like
                    # 'sk-telecom/model-v1' would be silently corrupted into the config…
                    models=result.models,
                    efforts=result.efforts,
                    efforts_by_model=result.efforts_by_model,
                    # …while `observed` is display EVIDENCE that also lands in the config, so it goes
                    # in scrubbed (re-scrubbed here in case it was mutated after assignment).
                    observed=result.scrubbed_observed(),
                    setup_template=result.setup_template,
                    calibrated_at=result.calibrated_at,
                )
                result.stored = True
                panel_error.clear_calibrated(agent)     # the /train "needs calibration" window: done
            except Exception as exc:  # noqa: BLE001 — surface a write failure without losing the probe
                result.error = f"probe ok but store failed: {exc}"
                result.stored = False
    return result


def _calibrate_via_pane(agent: str, *, transport=None) -> CalibrationResult:  # TRAIN-MODULE: scratch-pane calibration
    probe = _PANE_PROBES.get(agent)
    if probe is None:
        return CalibrationResult(agent=agent, error=f"no pane probe for agent: {agent!r}")
    transport = transport or panes.LiveTransport()
    handle = transport.spawn(role="calib", runtime=agent, cwd=_scratch_dir())
    if handle is None:
        # A placeholder runtime (config.CREW_RUNTIMES = 'crew-runtime-not-configured'; none today)
        # has no CLI to probe — that's an honest 'no switch surface observed', not a fabricated list,
        # not a crash. Any OTHER agent failing to spawn is a real error.
        if agent in getattr(config, "CREW_RUNTIME_PLACEHOLDERS", ()):
            r = CalibrationResult(agent=agent, models=[], efforts=[])
            r.observed = {"kind": "runtime_not_configured", "surface_seen": False,
                          "note": f"{agent} runtime is not configured (placeholder) — no CLI to probe"}
            r.note = f"{agent} runtime not configured — no switch surface observed (honest no-op)."
            return r
        return CalibrationResult(agent=agent, error=f"could not spawn a scratch {agent} pane")
    try:
        if not transport.wait_ready(handle):
            # boot never settled — proceed anyway; a junk capture is caught by the parser (old list
            # kept) — UNLESS a pop-up holds the pane (2026-11-12): nothing is typed into it, and the
            # result names the screen instead of a parse failure.
            blocked_by = getattr(transport, "popup_blocked", None)
            view = blocked_by(handle) if blocked_by is not None else None
            if view is not None:
                return CalibrationResult(
                    agent=agent, evidence=view.excerpt,
                    error=panes.PopupRefused("calib", handle, view, "the boot gate").line())
        # A fresh scratch dir can boot into a 'trust this folder' safety menu that eats the first
        # probe command (claude/antigravity) — confirm it before typing the model command.
        guarded = GuardedTransport(transport, agent)
        _dismiss_trust_prompt(guarded, handle)
        # a failed probe says what the pane showed (a sign-in anywhere on it, else the frame
        # it failed on) -- read only, before the pane is closed
        return guarded.finish(guarded.explain_failure(handle, probe(guarded, handle)))
    except DegradedScreen as exc:
        return CalibrationResult(agent=agent, error=str(exc), evidence=exc.screen)
    finally:
        try:
            transport.close(handle)     # targeted force-DELETE — ONLY the pane we spawned
        except Exception:  # noqa: BLE001
            pass
