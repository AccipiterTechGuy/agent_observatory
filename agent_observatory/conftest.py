"""Session-level gate check: a run must cover every root ``testpaths`` names.

WHY THIS FILE EXISTS. ``pytest.ini`` lists two roots — ``tests`` and ``loop_engine/tests`` — and
the second one is there because of a defect its own comment records:

    "loop_engine ships its tests INSIDE the package ... They were therefore never collected by a
     bare `pytest` run — including the keep-going integration regression this card exists to add,
     which is not a regression guard if nothing runs it."

A path argument silently undoes that fix. ``pytest tests/`` collects 201 fewer tests than
``pytest`` and prints the same green line, which re-creates the exact condition the comment
describes: guards that exist and never run. It has already produced a false reading in this run —
a gate number ~200 below baseline on a clean tree, caught only because the baseline was written
down. The next person may not have one.

So the number is not pinned (a count is brittle and says nothing about which tests are missing);
the PROPERTY is: every root ``testpaths`` names contributed at least one test to this run.

SEVERITY IS DELIBERATELY TWO-LEVEL, because a check that makes ordinary work impossible gets
turned off, and a check that is off is worth nothing:

  * A NARROW invocation — a file, a node id, ``-k``/``-m``, ``--lf`` — is somebody working, not
    somebody running the gate. It gets a note, never a failure.
  * Anything else, which is to say a bare run or a run given only directories, IS the gate
    gesture. If a root contributed nothing it fails the session with a non-zero exit, because the
    exit status is the thing a gate reader actually trusts and the green summary line is the
    thing that misled us.

Kept free of package imports on purpose: ``tests/test_gate_completeness.py`` copies this file into
a throwaway two-root project and runs a real pytest against it, which is the only way to grade the
hooks rather than the helpers.
"""
from __future__ import annotations

import os

# Every Python CHILD a test starts (a CLI script, a nested pytest) writes its stdout/stderr as
# UTF-8 — what the tests decode it as (encoding="utf-8"). Without this a child on Windows writes
# a pipe in the ANSI code page (cp1252): an "—" or "✓" then fails to decode inside subprocess's
# reader thread, which Python reports as stdout=None. A no-op on Linux/macOS (already UTF-8).
# stdio only: the product's own file I/O default (PYTHONUTF8) is deliberately NOT changed.
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

import shutil  # noqa: E402
import sys  # noqa: E402


# BYTECODE GOES TO A PER-USER CACHE, NEVER INTO THE TREE. Shells and every train command here
# export PYTHONDONTWRITEBYTECODE=1 so a checkout under audit stays free of __pycache__. That also
# meant every run, on every xdist worker, re-rewrote the asserts of ~370 test files and recompiled
# each module from source: 23 s of collection that a warm cache does in 6 s. A pycache PREFIX
# outside the checkout keeps the tree clean AND the cache warm. In-process only (os.environ is not
# touched), so a child process a test starts behaves exactly as before. An explicit
# PYTHONPYCACHEPREFIX wins.
def _test_pycache_dir() -> str:
    home = os.path.expanduser("~")
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local")
    elif sys.platform == "darwin":
        base = os.path.join(home, "Library", "Caches")
    else:
        base = os.environ.get("XDG_CACHE_HOME", "")
        if not os.path.isabs(base):                 # the XDG spec: a relative value is invalid
            base = os.path.join(home, ".cache")
    return os.path.join(base, "agent_observatory", "test-pycache")


def _prune_vanished(prefix: str) -> None:
    """Drop the cache of every directory that no longer exists, so finished train worktrees do
    not pile up. The prefix mirrors absolute source paths, so a cached directory with no real
    twin can only be stale. Deleting a cache costs a recompile, never a wrong answer: a .pyc is
    checked against its source's size and mtime when read. Not on Windows, where the mirror
    drops the drive letter and a twin cannot be told apart from one on another drive."""
    if os.name == "nt":
        return
    for dirpath, dirnames, _files in os.walk(prefix):
        real = os.path.join(os.sep, os.path.relpath(dirpath, prefix))
        keep = []
        for name in dirnames:
            if os.path.isdir(os.path.join(real, name)):
                keep.append(name)
            else:
                shutil.rmtree(os.path.join(dirpath, name), ignore_errors=True)
        dirnames[:] = keep


if not sys.pycache_prefix:
    try:
        sys.pycache_prefix = _test_pycache_dir()
        os.makedirs(sys.pycache_prefix, exist_ok=True)
        if not os.environ.get("PYTEST_XDIST_WORKER"):      # the controller prunes, once
            _prune_vanished(sys.pycache_prefix)
        sys.dont_write_bytecode = False
    except OSError:
        sys.pycache_prefix = None                          # unwritable cache: run as before
else:
    sys.dont_write_bytecode = False

#: Not one of pytest's own (0-5). An incomplete gate is not "tests failed" and must not be
#: mistaken for it.
EXIT_INCOMPLETE_GATE = 6

#: Options that mean "run a subset on purpose". A run carrying any of these is somebody working.
_NARROWING_FLAGS = {
    "-k", "-m", "--deselect", "--lf", "--last-failed", "--ff", "--failed-first",
    "--sw", "--stepwise", "--stepwise-skip",
}
#: NOT in that set on purpose: --collect-only. Measuring the gate is exactly when the wrong
#: invocation misleads — the audit that raised this measured `pytest tests/ --collect-only` and
#: got 201 fewer with nothing to say so.

_state: dict = {"roots": [], "nodeids": set(), "last_line": ""}


# --- the decision, as pure functions so a test can execute it directly -----------------

def roots_missing_from(nodeids, roots) -> list:
    """Roots that no collected node id lives under, in ``roots`` order.

    Node ids are rootdir-relative and ``/``-separated on every platform pytest supports, which is
    why a prefix test is enough and a path resolve is not needed. ``tests`` and
    ``loop_engine/tests`` do not shadow each other under it.
    """
    seen = set()
    for nodeid in nodeids:
        head = str(nodeid).replace("\\", "/")
        for root in roots:
            if head == root or head.startswith(root.rstrip("/") + "/"):
                seen.add(root)
    return [r for r in roots if r not in seen]


def is_narrow_invocation(args) -> bool:
    """True when the command line asked for a subset rather than the suite."""
    for arg in args:
        if arg.startswith("-"):
            if arg.split("=", 1)[0] in _NARROWING_FLAGS:
                return True
            continue
        if "::" in arg:
            return True
        if arg.endswith(".py"):
            return True
    return False


def gate_message(missing, roots, *, fatal: bool = True) -> str:
    """The headline says which of the two situations this is. Calling a deliberate ``-k`` run an
    INCOMPLETE GATE would train the reader to skip the words, and then the fatal one reads the
    same as the harmless one."""
    named = ", ".join(missing)
    return (
        f"{'INCOMPLETE GATE' if fatal else 'PARTIAL RUN'} — {len(roots) - len(missing)} of "
        f"{len(roots)} testpaths roots contributed tests.\n"
        f"  no tests ran from: {named}\n"
        f"  pytest.ini names : {', '.join(roots)}\n"
        f"This is NOT the full suite, and the summary line above is green anyway — which is the\n"
        f"whole reason this check exists. Run `pytest` from agent_observatory/ with no path so\n"
        f"testpaths applies. If a subset was the point, say so with -k/-m or name a file: those\n"
        f"are reported, not failed."
    )


# --- hooks -----------------------------------------------------------------------------

def pytest_configure(config):
    _state["roots"] = [str(p).replace("\\", "/").rstrip("/") for p in config.getini("testpaths")]
    _state["nodeids"] = set()
    # Added 2026-11-11: no test may restart the developer's REAL Codex service
    # (common/codex_service.py); its own tests switch this back on with monkeypatch.
    os.environ.setdefault("CODEX_SERVICE_SELF_HEAL", "0")


def pytest_itemcollected(item):
    # The collect-only signal. Under xdist this fires in the workers, so it cannot be the only
    # one — the reports read in the summary below are what the controller always has.
    _state["nodeids"].add(item.nodeid)


def _verdict(config, terminalreporter=None):
    roots = _state["roots"]
    if not roots:
        return None, False
    nodeids = set(_state["nodeids"])
    if terminalreporter is not None:
        for reports in terminalreporter.stats.values():
            for rep in reports:
                nodeid = getattr(rep, "nodeid", None)
                if nodeid:
                    nodeids.add(nodeid)
    missing = roots_missing_from(nodeids, roots)
    if not missing:
        return None, False
    narrow = is_narrow_invocation(list(config.invocation_params.args))
    return gate_message(missing, roots, fatal=not narrow), not narrow


def pytest_terminal_summary(terminalreporter, exitstatus, config):
    message, fatal = _verdict(config, terminalreporter)
    if not message:
        return
    terminalreporter.write_sep("=", "INCOMPLETE GATE" if fatal else "partial run", red=fatal,
                               yellow=not fatal, bold=True)
    terminalreporter.write_line(message)
    if not fatal:
        terminalreporter.write_line(
            "(reported, not failed: this invocation asked for a subset on purpose)")


def pytest_sessionfinish(session, exitstatus):
    # Only ever turns a PASS into a failure. A run that already failed keeps its own status —
    # replacing it would hide the real result behind this one.
    if exitstatus != 0:
        return
    message, fatal = _verdict(session.config, _reporter(session.config))
    if fatal:
        session.exitstatus = EXIT_INCOMPLETE_GATE
        _state["last_line"] = (
            f"INCOMPLETE GATE — exit {EXIT_INCOMPLETE_GATE}, NOT a pass: no tests ran from "
            f"{message.splitlines()[1].split(':', 1)[1].strip()} (see the block above)")


def pytest_unconfigure(config):
    """The one line that lands BELOW pytest's own summary.

    An audit made the point that closes this: the block above is printed before pytest's final
    line, and every gate command in this run — mine and the auditor's — ends in ``| tail -1``. So
    the explanation was above the fold and the green summary was the last thing anybody saw, which
    is the exact failure mode the check exists for, one layer out. ``pytest_unconfigure`` runs
    after the terminal reporter has finished, so this is the last line of the run.

    Only the FATAL case does this. A deliberate ``-k`` run printing below the summary every time
    would be noise, and noise is how a reader learns to stop looking.
    """
    line = _state.get("last_line")
    if line and _reporter(config) is not None:      # a reporter means this is not an xdist worker
        print(line)
    _state["last_line"] = ""


def _reporter(config):
    try:
        return config.pluginmanager.get_plugin("terminalreporter")
    except Exception:                                                   # noqa: BLE001
        return None
