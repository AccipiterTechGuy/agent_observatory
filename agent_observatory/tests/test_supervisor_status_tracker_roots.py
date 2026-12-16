"""`Tool/supervisor_status_tracker.py` finds the runs of the checkout it belongs to.

MAC-027 (2026-11-11). Its ``ROOTS`` used to be six literal checkout paths on one machine.
On any other machine — a Mac checkout under
``~/Projects``, a fresh clone anywhere — ``--list`` answered "no runs found" and a run id
answered "run not found" (exit 3) while the run's log was on disk. The `crew-train` skill
tells an agent to wait on exactly this tool, so on such a machine the documented way to
watch a run could not see one.

The tool is a stdlib-only script (``Tool/`` is not a package), so it is loaded by path and
run as a real subprocess — the way the skill runs it.
"""
from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[1] / "Tool" / "supervisor_status_tracker.py"
RUN_ID = "2026-11-11_0042"
PASS_LINE = "[2026-11-11T10:00:00+00:00] Supervisor (supervisor): DECISION: PASS — verified\n"


def _load(path: Path = TOOL):
    spec = importlib.util.spec_from_file_location(f"_tracker_{abs(hash(str(path)))}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _install(root: Path) -> Path:
    """A copy of the tool inside a fake checkout at ``root``. ``_run`` passes a minimal
    environment, so no ``OBSERVATORY_EXTRA_RUN_ROOTS`` of the developer's shell leaks in and
    the tests see only the runs they create."""
    target = root / "agent_observatory" / "Tool" / TOOL.name
    target.parent.mkdir(parents=True)
    target.write_text(TOOL.read_text(encoding="utf-8"), encoding="utf-8")
    return target


def _run(tool: Path, *args: str, env_extra: dict | None = None) -> subprocess.CompletedProcess:
    # A minimal environment: the run-dir overrides of the developer's shell (or of the suite
    # this test may be running inside) must not leak into the lookup under test.
    # PYTHONIOENCODING: the tool prints "—"; a piped child on Windows would write it in the ANSI
    # code page, which this side then reads as UTF-8.
    env = {"PATH": "/usr/bin:/bin", "PYTHONIOENCODING": "utf-8", **(env_extra or {})}
    return subprocess.run([sys.executable, str(tool), *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=60, env=env)


def _write_run(runs_dir: Path, name: str = "log.md", run_id: str = RUN_ID) -> Path:
    log = runs_dir / run_id / name
    log.parent.mkdir(parents=True)
    log.write_text(PASS_LINE, encoding="utf-8")
    return log


def test_a_checkout_anywhere_finds_its_own_train_run(tmp_path):
    root = tmp_path / "Projects" / "agent_observatory_clone"
    tool = _install(root)
    log = _write_run(root / "train_runs")

    listed = _run(tool, "--list")
    assert listed.returncode == 0, listed.stdout + listed.stderr
    assert RUN_ID in listed.stdout and str(log) in listed.stdout

    watched = _run(tool, RUN_ID, "--kind", "train", "--timeout", "5", "--poll", "1")
    assert watched.returncode == 0, watched.stdout + watched.stderr      # supervisor PASS
    assert f"RESULT: PASS — {RUN_ID}" in watched.stdout


def test_crew_and_hub_runs_of_the_same_checkout_are_found_too(tmp_path):
    root = tmp_path / "suite"
    tool = _install(root)
    _write_run(root / "crew_runs", run_id="2026-11-11_0001")
    _write_run(root / "agent_observatory" / "space_hub" / "runs", name="run.log",
               run_id="2026-11-11_0002")

    listed = _run(tool, "--list")
    assert listed.returncode == 0, listed.stdout + listed.stderr
    kinds = {line.split()[0] for line in listed.stdout.splitlines() if line.strip()}
    assert kinds == {"crew", "hub"}


@pytest.mark.parametrize("worktrees", [".train-worktrees", ".crew-worktrees"])
def test_a_worktree_copy_tracks_the_runs_of_the_installation_that_owns_it(tmp_path, worktrees):
    """A role agent works in ``<root>/.train-worktrees/<id>``; the runs are in ``<root>``."""
    root = tmp_path / "suite"
    tool = _install(root / worktrees / "2026-11-11_0042")
    log = _write_run(root / "train_runs")

    listed = _run(tool, "--list", "--kind", "train")
    assert listed.returncode == 0, listed.stdout + listed.stderr
    assert str(log) in listed.stdout


def test_the_engines_run_dir_overrides_are_honoured(tmp_path):
    tool = _install(tmp_path / "suite")
    log = _write_run(tmp_path / "elsewhere" / "train")

    assert _run(tool, "--list").returncode == 3                     # not under the checkout
    listed = _run(tool, "--list",
                  env_extra={"OBSERVATORY_TRAIN_RUNS_DIR": str(tmp_path / "elsewhere" / "train")})
    assert listed.returncode == 0, listed.stdout + listed.stderr
    assert str(log) in listed.stdout


def test_no_runs_is_still_reported_as_exit_3(tmp_path):
    tool = _install(tmp_path / "suite")
    listed = _run(tool, "--list")
    assert listed.returncode == 3
    assert "no runs found" in listed.stdout
    missing = _run(tool, RUN_ID)
    assert missing.returncode == 3
    assert "run not found" in missing.stderr


def _real(roots) -> set:
    """Roots as the tool de-duplicates them: by kind and resolved path."""
    return {(kind, os.path.realpath(root)) for kind, root, _name in roots}


def test_one_log_is_never_listed_twice_when_an_extra_root_is_this_checkout(tmp_path):
    """An extra root may BE this checkout: its roots must merge, or ``find_run`` would see two
    hits for one log."""
    tracker = _load()
    suite = tmp_path / "suite"
    fake_tool = str(suite / "agent_observatory" / "Tool" / "x.py")
    env = {tracker.EXTRA_ROOTS_ENV: str(suite)}
    roots = tracker._all_roots(fake_tool, environ=env)
    assert len(roots) == len(_real(roots))                          # each real folder once
    assert _real(roots) == _real(tracker.checkout_roots(fake_tool, environ={}))


def test_extra_installations_are_searched_after_this_checkout(tmp_path):
    tracker = _load()
    fake_tool = str(tmp_path / "here" / "agent_observatory" / "Tool" / "x.py")
    others = [tmp_path / "a", tmp_path / "b"]
    env = {tracker.EXTRA_ROOTS_ENV: os.pathsep.join(map(str, others))}
    roots = tracker._all_roots(fake_tool, environ=env)
    assert roots[:3] == tracker.checkout_roots(fake_tool, environ=env)   # own roots first
    assert _real(tracker.extra_roots(env)) <= _real(roots)
    assert len(tracker.extra_roots(env)) == 6                          # three per installation
    assert tracker.extra_roots({}) == ()                               # nothing by default


def test_extra_roots_are_honoured_by_the_real_tool(tmp_path):
    tool = _install(tmp_path / "suite")
    log = _write_run(tmp_path / "other" / "crew_runs")
    assert _run(tool, "--list").returncode == 3
    listed = _run(tool, "--list", env_extra={"OBSERVATORY_EXTRA_RUN_ROOTS": str(tmp_path / "other")})
    assert listed.returncode == 0, listed.stdout + listed.stderr
    assert str(log) in listed.stdout
