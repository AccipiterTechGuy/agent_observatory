"""`suitectl doctor`'s Codex service section (added 2026-11-11, suite_control/codex_service.py)."""
from __future__ import annotations

import json
import os
import sys

import pytest

from suite_control import codex_service

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX shell stub")


def _fake_codex(tmp_path, info):
    stub = tmp_path / "codex"
    stub.write_text(f"#!/bin/sh\necho '{json.dumps(info)}'\n")
    stub.chmod(0o755)
    return str(stub)


def test_healthy_or_absent_codex_adds_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "home"))
    assert codex_service.service_report("") is None
    same = _fake_codex(tmp_path, {"status": "running", "cliVersion": "1.0", "appServerVersion": "1.0"})
    assert codex_service.service_report(same) is None


def test_stuck_service_and_version_drift_are_reported_with_fixes(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "app-server-daemon").mkdir(parents=True)
    (home / "app-server-daemon" / "daemon.stderr.log").write_text(
        "ERROR codex_app_server: Invalid configuration; using defaults. "
        "Failed to synchronize managed preferences\n")
    monkeypatch.setenv("CODEX_HOME", str(home))
    report = codex_service.service_report(_fake_codex(
        tmp_path, {"status": "running", "cliVersion": "0.167.0", "appServerVersion": "0.167.1"}))
    text = " ".join(report["warnings"])
    assert "codex app-server daemon restart" in text and "codex update" in text
    assert report["cli_version"] == "0.167.0" and report["service_version"] == "0.167.1"
