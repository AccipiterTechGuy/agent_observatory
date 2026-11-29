"""The unit's one read of operator settings: how long a SENT image is kept.

``operator_settings.yaml`` → ``attachments.sent_retention_days`` (7 | 30 | 90, default 30). It is
read each time the sweep runs — never cached — so a change saved on ``/settings`` applies without a
restart. A missing or unreadable settings file falls back to the default: retention must never be
the reason an upload or a sweep fails.

The first screenshot card set a 14-day floor. 7 days is the one value below it, allowed only
because the operator chose it in the approved Settings mockup (2026-10-27).
"""
from __future__ import annotations

DEFAULT_RETENTION_DAYS = 30
ALLOWED_RETENTION_DAYS = (7, 30, 90)


def retention_days() -> int:
    """Days a sent image is kept (one of ``ALLOWED_RETENTION_DAYS``)."""
    try:
        from operator_settings import store as ops
        days = ops.load()["attachments"]["sent_retention_days"]
    except Exception:  # noqa: BLE001 — see module docstring
        return DEFAULT_RETENTION_DAYS
    return days if days in ALLOWED_RETENTION_DAYS else DEFAULT_RETENTION_DAYS
