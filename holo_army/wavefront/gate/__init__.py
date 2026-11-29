"""The fail-closed risk gate — the single authorization point for tool effects (HA-0.8).

``policy.Gate`` is the in-process risk table (read/write/exec) every tool consults; ``observatory``
is the cross-pane effect router layered on top, routing privileged effects through the observatory's
``actions.py`` envelopes (and rendering the inline write diff).
"""
from .catalog import EXEC_CATALOG, SAFE_DEFAULTS, catalog_payload, is_escape_class
from .observatory import EffectResult, ObservatoryGate, diff_for_write
from .policy import (
    Decision,
    Gate,
    confine_exec_args_from_env,
    exec_allowlist_from_env,
    exec_allowlist_matches,
    exec_allowlist_matching_entry,
    exec_allowlist_released_from_env,
    release_from_jail_from_env,
)

__all__ = [
    "Decision", "Gate", "ObservatoryGate", "EffectResult", "diff_for_write",
    "exec_allowlist_matches", "exec_allowlist_matching_entry", "exec_allowlist_from_env",
    "exec_allowlist_released_from_env", "confine_exec_args_from_env", "release_from_jail_from_env",
    "EXEC_CATALOG", "SAFE_DEFAULTS", "catalog_payload", "is_escape_class",
]
