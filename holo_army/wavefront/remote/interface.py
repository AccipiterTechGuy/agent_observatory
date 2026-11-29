"""HA-0.11 — the remote-control SEAM. Ships in v1, **OFF and no-op**. No socket is opened here.

This is the security-critical seam from ``09_remote_placeholder.md §2``: the ``RemoteControl``
interface + the ``REMOTE_ACTION_ALLOWLIST`` (with the DENIED rows kept explicit so the boundary is
visible in code review) + the ``DisabledRemoteControl`` default + the ``get_remote_control()`` factory.

Design rules baked into the type (09 §2.1):
  * **Fail-closed by construction** — the default instance is ``DisabledRemoteControl`` whose every
    ``dispatch`` returns ``RemoteResult(ok=False, reason="remote_disabled")``. It never even looks at
    the action; there is no remote in v1.
  * **Allowlist is the contract** — the ONLY reachable actions are READ_ONLY / SPAWN / CONTROL rows;
    DENIED rows (``bash``/``send_keys``/``write_file``/``spawn_pane``) are listed to document the
    boundary, never to dispatch.
  * **No effect lives in this layer** — it validates + authorizes + rate-limits + audits; the actual
    crew/pane effect would go through the existing gate/actions surface (transport is Phase 3, gated).
"""
from __future__ import annotations

import enum
from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol


class RiskClass(enum.Enum):
    READ_ONLY = "read_only"   # no effect; returns state
    SPAWN = "spawn"           # creates autonomous agents → RCE-by-design
    CONTROL = "control"       # interrupt/stop existing units
    DENIED = "denied"         # never remote-permitted (kept here to document the boundary)


@dataclass(frozen=True)
class RemoteAction:
    name: str
    risk: RiskClass
    # rate limit: max invocations per window, and the window in seconds
    max_per_window: int
    window_s: int
    # arg schema is intentionally tiny & flat (weak-model + audit friendliness)
    required_args: tuple[str, ...] = ()


# The ALLOWLIST — the security contract. DENIED actions are listed so the boundary is explicit
# in code review, not implied by omission.
REMOTE_ACTION_ALLOWLIST: dict[str, RemoteAction] = {
    "get_status": RemoteAction("get_status", RiskClass.READ_ONLY, max_per_window=60, window_s=60),
    "list_crews": RemoteAction("list_crews", RiskClass.READ_ONLY, max_per_window=60, window_s=60),
    "start_crew": RemoteAction("start_crew", RiskClass.SPAWN, max_per_window=3, window_s=600,
                               required_args=("goal",)),
    "abort_crew": RemoteAction("abort_crew", RiskClass.CONTROL, max_per_window=10, window_s=60,
                               required_args=("crew_id",)),
    # --- explicitly DENIED (documented, never dispatched) ---
    "bash": RemoteAction("bash", RiskClass.DENIED, 0, 1),
    "send_keys": RemoteAction("send_keys", RiskClass.DENIED, 0, 1),
    "write_file": RemoteAction("write_file", RiskClass.DENIED, 0, 1),
    "spawn_pane": RemoteAction("spawn_pane", RiskClass.DENIED, 0, 1),  # raw pane spawn (non-crew)
}


def is_dispatchable(action: str) -> bool:
    """True only for an allowlisted, non-DENIED action. Unknown OR DENIED → False (fail-closed).

    This is the single boundary predicate a future transport must consult before any effect — a
    DENIED row (``bash``/``send_keys``/…) is never dispatchable, and neither is anything off the list.
    """
    entry = REMOTE_ACTION_ALLOWLIST.get(action)
    return entry is not None and entry.risk is not RiskClass.DENIED


@dataclass(frozen=True)
class RemoteIdentity:
    """Who the caller proved to be. Populated by the (future) auth layer; empty when disabled."""
    subject: str = ""      # token id / mTLS CN
    transport: str = ""    # "disabled" | "wss-overlay" | "mtls" | ...
    peer: str = ""         # remote address as seen post-overlay (for audit)


@dataclass(frozen=True)
class RemoteResult:
    ok: bool
    # machine reason on failure: remote_disabled|not_allowlisted|unauthorized|rate_limited|gate_refused
    reason: str = ""
    data: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AuditRecord:
    """The shape every dispatch — allowed or refused — appends (HA-3.1 wires the sink; v1 defines it)."""
    action: str
    subject: str
    transport: str
    peer: str
    ok: bool
    reason: str


class RemoteControl(Protocol):
    """The seam. Callers depend on THIS, never on a concrete transport."""
    enabled: bool

    def dispatch(self, action: str, args: Mapping[str, Any],
                 identity: RemoteIdentity) -> RemoteResult: ...


class DisabledRemoteControl:
    """v1 DEFAULT. A hard no-op. Importing/holding this opens nothing and accepts nothing."""
    enabled = False

    def dispatch(self, action, args, identity):  # noqa: ANN001
        # Fail-closed: we don't even look at the action. There is no remote in v1.
        return RemoteResult(ok=False, reason="remote_disabled")


def get_remote_control() -> RemoteControl:
    """Single factory. v1 ALWAYS returns the disabled stub unless the (future) flag is set AND a
    transport is wired. Until then it is impossible to get a live RemoteControl."""
    from . import config  # wavefront/remote config
    if not config.REMOTE_ENABLED:           # default False
        return DisabledRemoteControl()
    # ---- DEFERRED (not built in v1) ----
    raise NotImplementedError(
        "REMOTE_ENABLED is set but no transport is built. Refusing to fabricate a live remote. "
        "Build wavefront/remote/transport.py + auth.py under a security review first (see 09 §3/§4/§5)."
    )
