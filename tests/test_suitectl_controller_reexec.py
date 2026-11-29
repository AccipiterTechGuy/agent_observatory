"""`suitectl.py` hands itself to the checkout's controller venv — unless told not to.

MAC-005 added the hand-over (a new terminal on macOS finds Apple's Python 3.9 first; the
controller in `.suite-controller/` is the interpreter the install chose). MAC-026 added the
`SUITECTL_NO_CONTROLLER_REEXEC=1` switch, because the hand-over also captured this suite's own
CLI tests: they ran on a production venv instead of the test interpreter whenever the
checkout under test had been installed.

A fake checkout is used — a copy of `suitectl.py` beside a fake controller that only reports
that it was reached — so neither the real controller nor the real suite is involved.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MARKER = "FAKE-CONTROLLER-REACHED"

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX shell stand-in for the controller")


@pytest.fixture
def fake_checkout(tmp_path):
    checkout = tmp_path / "checkout with space"
    controller = checkout / ".suite-controller" / "bin" / "python"
    controller.parent.mkdir(parents=True)
    shutil.copy2(ROOT / "suitectl.py", checkout / "suitectl.py")
    controller.write_text(f'#!/bin/sh\nprintf \'%s\\n\' "{MARKER}" "$@"\nexit 42\n', encoding="utf-8")
    controller.chmod(0o755)
    return checkout


def _run(checkout: Path, *args: str, **env_changes: str | None) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONPATH": str(ROOT), "SUITECTL_NO_BROWSER": "1"}
    for key, value in env_changes.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    return subprocess.run([sys.executable, str(checkout / "suitectl.py"), *args],
                          capture_output=True, text=True, encoding="utf-8", errors="replace",
                          env=env, timeout=120)


def test_by_default_the_cli_is_handed_to_the_controller_with_its_arguments(fake_checkout):
    out = _run(fake_checkout, "status", "--json", SUITECTL_NO_CONTROLLER_REEXEC=None)
    assert out.returncode == 42, out.stdout + out.stderr
    assert out.stdout.splitlines() == [
        MARKER, str((fake_checkout / "suitectl.py").resolve()), "status", "--json"]


def test_the_switch_keeps_the_callers_interpreter(fake_checkout):
    out = _run(fake_checkout, "--help", SUITECTL_NO_CONTROLLER_REEXEC="1")
    assert out.returncode == 0, out.stdout + out.stderr
    assert MARKER not in out.stdout
    assert "usage:" in out.stdout                       # argparse ran in THIS interpreter


@pytest.mark.parametrize("value", ["0", "", "true"])
def test_only_the_exact_value_1_switches_it_off(fake_checkout, value):
    out = _run(fake_checkout, "--help", SUITECTL_NO_CONTROLLER_REEXEC=value)
    assert out.returncode == 42 and MARKER in out.stdout, out.stdout + out.stderr


def test_this_suite_runs_its_cli_children_on_the_test_interpreter():
    """tests/conftest.py sets the switch for the whole session; children inherit it."""
    assert os.environ.get("SUITECTL_NO_CONTROLLER_REEXEC") == "1"
    probe = subprocess.run([sys.executable, "-c",
                            "import os; print(os.environ.get('SUITECTL_NO_CONTROLLER_REEXEC'))"],
                           capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert probe.stdout.strip() == "1"
