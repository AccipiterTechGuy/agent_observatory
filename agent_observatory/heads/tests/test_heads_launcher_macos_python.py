"""`bin/heads` on macOS says what is wrong when only an old Python is available.

MAC-031 (2026-11-11). On a Mac the launcher uses the suite's controller interpreter
(`<suite>/.suite-controller`), and without one falls back to `python3` on PATH — on a stock
Mac that is Apple's 3.9. The launcher always passes `-P`, which Python < 3.11 rejects with
"Unknown option: -P" before any Python code runs, so the helpful "needs >= 3.11" message in
`heads/platform/darwin/control.py` could never be shown: the user (and the suite installer's
`[desktop]` step) saw only a usage dump and "exit 2".

The launcher is run for real from a throwaway tree (so this checkout's own controller is not
in play) with stand-in interpreters first on PATH.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "darwin",
                                reason="the launcher's macOS interpreter choice")

LAUNCHER = Path(__file__).resolve().parents[2] / "bin" / "heads"

#: Behaves like Apple's Python 3.9 for the two things the launcher does with it.
OLD_PYTHON = """#!/bin/sh
case "$1" in
  -c) exit 1 ;;                       # sys.version_info < (3, 11)  ->  SystemExit(True)
  -P) echo "Unknown option: -P" >&2; echo "usage: python3 [option] ..." >&2; exit 2 ;;
esac
exit 0
"""
#: A new-enough Python: passes the version probe, then reports how it was started.
NEW_PYTHON = """#!/bin/sh
if [ "$1" = "-c" ]; then exit 0; fi
printf 'ARGV:%s\\n' "$*"
printf 'PYTHONPATH:%s\\n' "$PYTHONPATH"
"""


def _tree(tmp_path: Path, python_script: str, *, controller: bool = False) -> tuple[Path, dict]:
    suite = tmp_path / "suite"
    launcher = suite / "agent_observatory" / "bin" / "heads"
    launcher.parent.mkdir(parents=True)
    shutil.copy2(LAUNCHER, launcher)
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    target = (suite / ".suite-controller" / "bin" / "python") if controller else fake_bin / "python3"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(python_script, encoding="utf-8")
    target.chmod(0o755)
    if controller:                      # PATH offers only the OLD one: the controller must win
        (fake_bin / "python3").write_text(OLD_PYTHON, encoding="utf-8")
        (fake_bin / "python3").chmod(0o755)
    env = {"PATH": f"{fake_bin}:/usr/bin:/bin", "HOME": str(tmp_path)}
    return launcher, env


def _run(launcher: Path, env: dict, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([str(launcher), *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", env=env, timeout=60)


@pytest.mark.parametrize("args", [("install",), ("--station",), ("status",)])
def test_an_old_python_gets_a_plain_message_not_a_usage_dump(tmp_path, args):
    launcher, env = _tree(tmp_path, OLD_PYTHON)
    done = _run(launcher, env, *args)
    assert done.returncode == 2
    assert "older than Python 3.11" in done.stderr
    assert "./install.sh" in done.stderr and "PYTHON_BIN=" in done.stderr
    assert "Unknown option" not in done.stderr and "usage:" not in done.stderr
    assert all(line.startswith("heads: ") for line in done.stderr.splitlines())   # the installer
    # step reports the last "heads:" line as the reason


def test_a_new_enough_python_is_started_exactly_as_before(tmp_path):
    launcher, env = _tree(tmp_path, NEW_PYTHON)
    obs = str(launcher.parent.parent.resolve())
    done = _run(launcher, env, "--station")
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == ["ARGV:-P -m heads --station", f"PYTHONPATH:{obs}"]
    done = _run(launcher, env, "install")
    assert done.stdout.splitlines() == ["ARGV:-P -m heads.ctl install", f"PYTHONPATH:{obs}"]


def test_the_suite_controller_is_preferred_over_an_old_python_on_path(tmp_path):
    launcher, env = _tree(tmp_path, NEW_PYTHON, controller=True)
    done = _run(launcher, env, "status")
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines()[0] == "ARGV:-P -m heads.ctl status"


def test_an_explicit_python_bin_is_not_second_guessed(tmp_path):
    """PYTHON_BIN is the documented override; the probe applies to the automatic choice only."""
    launcher, env = _tree(tmp_path, OLD_PYTHON)
    explicit = tmp_path / "chosen-python"
    explicit.write_text(NEW_PYTHON, encoding="utf-8")
    explicit.chmod(0o755)
    done = _run(launcher, {**env, "PYTHON_BIN": str(explicit)}, "--heads")
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines()[0] == "ARGV:-P -m heads --heads"
