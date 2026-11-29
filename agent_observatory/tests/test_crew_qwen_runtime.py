"""Focused Crew driver coverage for the Qwen Code runtime."""
from __future__ import annotations

import asyncio

from crew import drive


def test_qwen_runtime_kind_uses_label(monkeypatch):
    monkeypatch.setattr(drive.holo_terminal, "list_panes_rich", lambda: [
        {"pane_id": "qwen-pane", "label": "qwen", "command": "qwen"},
    ])
    assert drive._runtime_kind_for("qwen-pane") == "qwen"


def test_qwen_prepare_skips_consent_dialogs(monkeypatch):
    # Drive the REAL resolver off a ptyd-shaped session record: prepare_pane needs the pane's
    # HEIGHT as well as its kind now (the composer read window follows the grid), so the double
    # has to prove both are threaded through, not just the kind.
    monkeypatch.setattr(drive.holo_terminal, "list_panes_rich", lambda: [
        {"pane_id": "qwen-pane", "label": "qwen", "command": "qwen", "pane_height": 300},
    ])
    seen = {}

    async def _fake_prepare(pane_id, *, timeout, min_boot, skip_consent_dialogs,
                            kind="", rows=None):
        seen.update(pane_id=pane_id, timeout=timeout, min_boot=min_boot,
                    skip_consent_dialogs=skip_consent_dialogs, kind=kind, rows=rows)
        return {"ok": True, "ready": True}

    monkeypatch.setattr(drive, "_prepare_with_consent", _fake_prepare)
    result = asyncio.run(drive.prepare_pane("qwen-pane", timeout=12.0))
    assert result == {"ok": True, "ready": True}
    assert seen == {
        "pane_id": "qwen-pane", "timeout": 12.0, "min_boot": 1.0,
        "skip_consent_dialogs": True, "kind": "qwen", "rows": 300,
    }
