"""Holy Center capability lanes — the two operator switches (row 16), read at CALL TIME.

⚠ POST-BAKER→TRAIN (M3, the EXCISION): the baker's plan/stamp/launch tools these lanes
once gated (``list_plans`` / ``launch_crew`` / Save-plan) went out with the stamp/plan
legacy — the baker's reach now ends at DESIGNING (it only calls ``inject_train_card``).
So today these lanes gate NOTHING in the baker path; they are retained as the /settings
operator switches (surfaced via ``/api/holy/lanes`` + ``state()``) and a hook for a future
phase. The ``crew_sending``/env-floor plumbing is kept intact for that. The descriptions
below reflect the ORIGINAL gating design, kept for context.

Arming used to live in the ``HOLY_CENTER_ARM_LAUNCH`` env var; it now lives on the
``/settings`` page, split into TWO independent lanes so the operator can disable either
(or both). Both default **ON** — the stamp remains the real per-plan gate, and stamping
stays a human-only desk action (never a setting, never a tool):

  * **PLANNING** — the baker may use its planning tools (bake ideas into specs, save
    plans, list/read plans, suggest crews). OFF => /talk local chat still works, but the
    planning tools + the Save-plan route are refused with :data:`PLANNING_DISABLED_MSG`.
  * **CREW SENDING** — the baker may LAUNCH crews, on STAMPED plans only, exactly as
    sealed at stamp time. OFF => ``launch_crew`` always dry-runs (shows the command,
    starts nothing) and the tool result says so.

The env var is DEMOTED to an emergency override: ``HOLY_CENTER_ARM_LAUNCH=0`` at boot
FORCES crew-sending OFF regardless of the setting (a hard floor); otherwise the setting
rules (a legacy ``=1`` is inert — the lane already defaults ON).

Both readers hit the shared operator-settings store fresh each call (no caching) so a
Settings toggle takes effect with NO restart. They fail **open** to the documented
default-ON so a settings glitch never bricks /talk — the code stamp-gate in
:mod:`Local_AI_Chat.tools` is the real safety, these lanes are the operator's
coarse switches. The one exception: the crew-sending fail-open still honors the env
floor, since that is the emergency brake and must survive a broken store.
"""
from __future__ import annotations

import os

__all__ = [
    "PLANNING_DISABLED_MSG",
    "CREW_SENDING_DISABLED_MSG",
    "planning_enabled",
    "crew_sending_enabled",
    "state",
]

#: Refusal shown when the planning lane is OFF (tool results + the Save-plan route).
PLANNING_DISABLED_MSG = (
    "planning is disabled in Settings (Holy Center — Local LLM). Enable "
    "“Local LLM planning” there to bake, save, list, read, or suggest again."
)

#: Note shown when the crew-sending lane is OFF (launch_crew dry-runs instead of sending).
CREW_SENDING_DISABLED_MSG = (
    "crew sending is disabled in Settings (Holy Center — Local LLM), so I did NOT "
    "launch anything. Enable “Crew sending” there to send stamped plans for real."
)


def _effective() -> dict:
    """The resolved lanes from the operator-settings store (env floor already applied)."""
    from operator_settings import store as _store
    return _store.effective_holy_center()


def planning_enabled() -> bool:
    """True if the baker's planning tools + Save-plan are allowed (default ON)."""
    try:
        return bool(_effective()["planning_enabled"])
    except Exception:  # noqa: BLE001 — a settings glitch must never brick /talk
        return True  # fail open to the documented default-ON


def crew_sending_enabled() -> bool:
    """True if the baker may LAUNCH stamped crews for real (default ON).

    Honors the ``HOLY_CENTER_ARM_LAUNCH=0`` emergency floor even in the fail-open
    path, so the brake works when the settings store itself is unreachable.
    """
    try:
        return bool(_effective()["crew_sending_enabled"])
    except Exception:  # noqa: BLE001
        return os.environ.get("HOLY_CENTER_ARM_LAUNCH") != "0"


def state() -> dict:
    """UI-facing snapshot of both lanes (+ env-floor context). Fails open to defaults."""
    try:
        eff = _effective()
        return {
            "planning_enabled": bool(eff["planning_enabled"]),
            "crew_sending_enabled": bool(eff["crew_sending_enabled"]),
            "crew_sending_setting": bool(eff.get("crew_sending_setting", eff["crew_sending_enabled"])),
            "env_floor": bool(eff.get("env_floor", False)),
        }
    except Exception:  # noqa: BLE001
        floor = os.environ.get("HOLY_CENTER_ARM_LAUNCH") == "0"
        return {
            "planning_enabled": True,
            "crew_sending_enabled": not floor,
            "crew_sending_setting": True,
            "env_floor": floor,
        }
