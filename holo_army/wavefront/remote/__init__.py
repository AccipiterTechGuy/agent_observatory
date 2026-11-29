"""The remote-control seam (HA-0.11) — OFF and no-op in v1. Opens no socket, accepts no byte.

Ships the ``09`` interface + action allowlist + off-by-default config now so the real transport
(Phase 3, gated, separate security review) drops in without refactoring callers.
"""
from .interface import (
    AuditRecord,
    DisabledRemoteControl,
    RemoteAction,
    RemoteControl,
    RemoteIdentity,
    RemoteResult,
    RiskClass,
    REMOTE_ACTION_ALLOWLIST,
    get_remote_control,
    is_dispatchable,
)

__all__ = [
    "AuditRecord",
    "DisabledRemoteControl",
    "RemoteAction",
    "RemoteControl",
    "RemoteIdentity",
    "RemoteResult",
    "RiskClass",
    "REMOTE_ACTION_ALLOWLIST",
    "get_remote_control",
    "is_dispatchable",
]
