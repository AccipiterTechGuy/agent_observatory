"""Focused Crew driver coverage for the Antigravity CLI runtime."""
from __future__ import annotations

import asyncio

from crew import drive


def test_antigravity_runtime_kind_uses_label(monkeypatch):
    monkeypatch.setattr(drive.holo_terminal, "list_panes_rich", lambda: [
        {"pane_id": "agy-pane", "label": "antigravity", "command": "agy"},
    ])
    assert drive._runtime_kind_for("agy-pane") == "antigravity"


def test_antigravity_runtime_kind_maps_agy_command(monkeypatch):
    monkeypatch.setattr(drive.holo_terminal, "list_panes_rich", lambda: [
        {"pane_id": "agy-pane", "label": "", "command": "agy"},
    ])
    assert drive._runtime_kind_for("agy-pane") == "antigravity"


def test_antigravity_prepare_confirms_workspace_trust(monkeypatch):
    # Drive the REAL resolver off a ptyd-shaped session record: prepare_pane needs the pane's
    # HEIGHT as well as its kind now (the composer read window follows the grid), so the double
    # has to prove both are threaded through, not just the kind.
    monkeypatch.setattr(drive.holo_terminal, "list_panes_rich", lambda: [
        {"pane_id": "agy-pane", "label": "", "command": "agy", "pane_height": 300},
    ])
    seen = {}

    async def _fake_prepare(pane_id, *, timeout, min_boot, skip_consent_dialogs,
                            kind="", rows=None):
        seen.update(pane_id=pane_id, timeout=timeout, min_boot=min_boot,
                    skip_consent_dialogs=skip_consent_dialogs, kind=kind, rows=rows)
        return {"ok": True, "ready": True}

    monkeypatch.setattr(drive, "_prepare_with_consent", _fake_prepare)
    result = asyncio.run(drive.prepare_pane("agy-pane", timeout=12.0))
    assert result == {"ok": True, "ready": True}
    assert seen == {
        "pane_id": "agy-pane", "timeout": 12.0, "min_boot": 4.0,
        "skip_consent_dialogs": False, "kind": "antigravity", "rows": 300,
    }
