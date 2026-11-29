"""HA-0.8 — the observatory effect router: the ONE surface for any **cross-pane** effect.

The in-process :class:`~holo_army.wavefront.gate.policy.Gate` (``policy.py``) decides whether a tool *may* run
by its ``risk_class`` (read auto · write-in-workspace auto · exec gated). This module is the layer
on top that actually performs a **cross-pane** privileged effect — typing into another pane,
stopping or closing one — and it does so ONLY through the observatory's documented ``actions.py``
envelopes (``send_to_pane_by_id`` / ``stop_pane`` / ``close_pane``). It never drives a terminal
directly, so it inherits that module's identity gate + fixed key allowlist for free (07 §3d, 01 §7).

Two jobs:

  * **diff rendering for writes.** A soldier's own read/write/edit touch its *own* workspace via
    normal file I/O in its own process — those don't come here. But the gate is what turns an applied
    write into the **unified diff** the TUI shows inline (``diff_for_write``). It captures the file's
    bytes *before* the write so the diff is exact.

  * **cross-pane routing, fail-closed.** ``route(effect, ...)`` dispatches a small, fixed set of
    cross-pane effects to ``actions.py``. An unknown effect, a missing ``pane_id``, or an observatory
    that isn't importable → a refusal with a teaching string, **never** a raw send and never a raise.

The observatory package is imported **lazily** (only when a cross-pane effect is actually routed) so
the core agent loop never hard-depends on the observatory being importable — a soldier editing files
in a plain checkout works with no observatory on the path at all.
"""
from __future__ import annotations

import difflib
from dataclasses import dataclass
from pathlib import Path

from .policy import Gate

# The fixed set of cross-pane effects this router will dispatch. Anything else is refused
# (fail-closed) — the router is NOT a generic proxy onto actions.py.
_CROSS_PANE_EFFECTS = ("send_to_pane", "stop_pane", "close_pane")


@dataclass
class EffectResult:
    ok: bool
    detail: str = ""
    envelope: dict | None = None  # the raw actions.py envelope, when one was returned


def _load_actions():
    """Import the observatory write surface lazily. Returns the module or ``None`` (never raises).

    The observatory lives in a sibling package (``agent_observatory/``). When a soldier runs as a
    ptyd pane the observatory is already on the path; in a bare checkout it may not be. We add the
    sibling dir to ``sys.path`` best-effort and import, degrading to ``None`` if it's genuinely absent.
    """
    try:
        from observatory import actions  # type: ignore
        return actions
    except Exception:
        pass
    try:
        import sys

        here = Path(__file__).resolve()
        # holo_army/wavefront/gate/observatory.py -> suite root is 4 parents up
        suite_root = here.parents[4]
        obs_pkg = suite_root / "agent_observatory"
        if obs_pkg.is_dir():
            sys.path.insert(0, str(obs_pkg))
            from observatory import actions  # type: ignore
            return actions
    except Exception:
        pass
    return None


def diff_for_write(path: str | Path, before: str, after: str) -> str:
    """A unified diff (``---``/``+++``/``@@``) for a write the gate authorized.

    ``before`` is the file's bytes BEFORE the write (``""`` for a freshly-created file). Returns ``""``
    when nothing changed. This is the inline-diff payload the TUI colorizes (HA-0.10).
    """
    name = str(path)
    diff = difflib.unified_diff(
        before.splitlines(keepends=True),
        after.splitlines(keepends=True),
        fromfile=f"a/{name}",
        tofile=f"b/{name}",
    )
    text = "".join(diff)
    # Guarantee a trailing newline on the last hunk line so terminals render it cleanly.
    if text and not text.endswith("\n"):
        text += "\n"
    return text


class ObservatoryGate:
    """Cross-pane effect router layered over the in-process :class:`Gate`.

    Construct with the same workspace as the soldier; ``policy`` defaults to a fresh
    :class:`Gate` if not supplied (so existing callers that already hold a ``Gate`` can pass it).
    """

    def __init__(self, workspace: str | Path, *, policy: Gate | None = None,
                 auto_approve_exec: bool = False):
        self.workspace = Path(workspace).resolve()
        self.policy = policy or Gate(self.workspace, auto_approve_exec=auto_approve_exec)

    # -- the risk surface (delegates to the in-process policy, named for the gate vocabulary) --
    def authorize(self, risk_class: str, *, detail: str = "", path=None):
        return self.policy.authorize(risk_class, detail=detail, path=path)

    # -- cross-pane routing -------------------------------------------------------------------
    def route(self, effect: str, pane_id: str, *, text: str | None = None,
              enter: bool = False, hard: bool = False) -> EffectResult:
        """Perform ONE cross-pane effect through ``actions.py``. Fail-closed on anything unknown.

        ``effect`` ∈ ``send_to_pane`` | ``stop_pane`` | ``close_pane``. ``send_to_pane`` types a
        LITERAL line (``send-keys -l`` under the hood) and, with ``enter=True``, presses Enter — both
        from the actions.py allowlist, never an arbitrary escape sequence. Returns an
        :class:`EffectResult`; the underlying ``{ok, ...}`` envelope is attached for assertions.
        """
        effect = str(effect or "").strip()
        if effect not in _CROSS_PANE_EFFECTS:
            return EffectResult(False, f"refused: unknown cross-pane effect {effect!r} (fail-closed)")
        pane_id = str(pane_id or "").strip()
        if not pane_id:
            return EffectResult(False, "refused: pane_id required for a cross-pane effect")

        actions = _load_actions()
        if actions is None:
            return EffectResult(False, "refused: observatory actions surface unavailable (no cross-pane effect)")

        try:
            if effect == "send_to_pane":
                if text is None and not enter:
                    return EffectResult(False, "refused: nothing to send")
                env = actions.send_to_pane_by_id(pane_id, text=text, enter=enter)
            elif effect == "stop_pane":
                env = actions.stop_pane(pane_id, hard=hard)
            else:  # close_pane
                env = actions.close_pane(pane_id)
        except Exception as exc:  # the actions envelopes never raise, but stay fail-closed regardless
            return EffectResult(False, f"refused: cross-pane effect raised {type(exc).__name__}: {exc}")

        ok = bool(env.get("ok"))
        detail = "sent" if ok else (env.get("error") or "refused")
        return EffectResult(ok, detail, envelope=env)
