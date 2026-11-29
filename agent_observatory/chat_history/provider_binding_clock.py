"""Read-only committed-input seam for the provider binding clock.

The coordinator is deliberately blind to observatory status-system symbols. This small
chat-history adapter owns the one ptyd ledger read needed to distinguish accepted sendbox traffic
from direct-terminal traffic; it performs no writes and returns ``None`` on uncertainty.
"""
from __future__ import annotations


def input_log(pane_id: str):
    try:
        from observatory import ptyd_client
        return ptyd_client.input_log(str(pane_id), after=0)
    except Exception:  # noqa: BLE001 — the coordinator keeps the fail-closed spawn direction
        return None
