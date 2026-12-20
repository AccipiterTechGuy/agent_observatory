"""Pytest bootstrap for the agent_observatory test suite.

Makes the package importable regardless of the cwd pytest is launched from:
the package root (the dir that holds `app.py`, `observatory/`, `templates/`,
`static/`, `tests/`) is prepended to sys.path so `import observatory.*` and
`import app` resolve. No I/O beyond path math.

Store isolation (train card 2026-07-25_0004): every pane_logs store root
(RECORDER_DIR / CHAT_HISTORY_DIR / CODE_HISTORY_DIR / TOOL_CALLS_DIR) is
redirected to pytest tmp for EVERY test — two layers so no write can ever
reach the live ``<repo>/pane_logs/``:

  * a SESSION layer (one shared root) is the safety net for writes that
    outlive their test — e.g. a ``_CHAT_WRITE_POOL`` job submitted by an
    endpoint fires after the test's own fixtures tore down; with only a
    per-test redirect that late write would land in the live store (this is
    exactly how run-0001's live registry got clobbered). After each test's
    per-test layer is undone, config still points at the session tmp root.
  * a PER-TEST layer (autouse, function scope) gives each test a fresh
    empty store, so tests that never redirect their own dirs stay hermetic.

A session guard fingerprints the live ``pane_logs/`` before the first test
and asserts it is byte/mtime-identical after the last — a test that manages
to write there anyway (a future subprocess with a scrubbed env, a hardcoded
path) FAILS the run. See tests/store_guard.py and tests/test_store_isolation.py.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

# tests/ -> package root (one level up).
PKG_ROOT = Path(__file__).resolve().parent.parent

if str(PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(PKG_ROOT))

# tests/ itself is on sys.path in pytest's prepend import mode (no __init__.py here).
from store_guard import (  # noqa: E402
    fingerprint_diff,
    live_store_root,
    redirect_store_roots,
    store_entity_ids,
    store_fingerprint,
    unexplained_changes,
)


@pytest.fixture(scope="session", autouse=True)
def _isolated_operator_settings(tmp_path_factory):
    """Session-wide redirect of the OPERATOR SETTINGS file (the same safety-net as the store
    roots, for the same reason): the suite's behaviour must never depend on what the operator
    has saved in the real ``config/operator_settings.yaml``.

    Found live 2026-08-14: a scratch observatory left ``chat_history.transcript_source:
    provider`` in the worktree's yaml, and ``test_actions``' spawn pin failed — the spawn path
    READS that setting at spawn time by design, so an ambient file flips real behaviour under
    tests that assume fresh-install defaults. Env-layer redirect, so subprocesses inherit it
    too; a test that sets its own OBSERVATORY_OPERATOR_SETTINGS_PATH (every settings test
    does) simply overrides this per-test.
    """
    path = tmp_path_factory.mktemp("operator_settings_session") / "operator_settings.yaml"
    mp = pytest.MonkeyPatch()
    mp.setenv("OBSERVATORY_OPERATOR_SETTINGS_PATH", str(path))
    # the HologramChat speech settings import the desktop app's config.json once; never the
    # operator's real one under the suite
    mp.setenv("OBSERVATORY_HOLO_NATIVE_CONFIG", str(path.parent / "desktop_head_config.json"))
    yield path
    mp.undo()


@pytest.fixture(scope="session", autouse=True)
def _isolated_hermes_config(tmp_path_factory):
    """Point hermes calibration at a non-existent config (session-wide, autouse).

    ``conveyor_engine.calibration.hermes_local`` reads the operator's ``~/.hermes/config.yaml`` for
    local-router aliases; tests must never depend on that file. A test that wants aliases sets its own
    OBSERVATORY_HERMES_CONFIG (monkeypatch, function scope), which wins over this one."""
    mp = pytest.MonkeyPatch()
    mp.setenv("OBSERVATORY_HERMES_CONFIG", str(tmp_path_factory.mktemp("hermes") / "no-config.yaml"))
    # The Hermes pane tag (observatory/hermes_pane_tag.py) reads llmr's status for a local model;
    # the suite must never depend on (or poll) the operator's live router. Empty = "not reachable".
    mp.setenv("OBSERVATORY_LLMR_STATUS_URL", "")
    yield
    mp.undo()



@pytest.fixture(scope="session")
def _isolated_store_session_root(tmp_path_factory):
    """Session-wide redirect of every pane_logs store root (the safety-net layer).

    Uses a manual MonkeyPatch because the builtin is function-scoped. Undone only when
    the whole suite is done, so config NEVER sits at the live default inside a test run.
    """
    root = tmp_path_factory.mktemp("pane_logs_store_session")
    mp = pytest.MonkeyPatch()
    redirect_store_roots(mp, root)
    yield root
    mp.undo()


@pytest.fixture(autouse=True)
def _isolated_store_per_test(tmp_path, monkeypatch, _isolated_store_session_root):
    """Per-test redirect of every pane_logs store root to a fresh tmp dir (autouse).

    Runs before the test's own fixtures, so a test/module that monkeypatches the same
    config attributes to its own tmp dir simply overrides this — unchanged behaviour for
    the tests that were already careful. Returns the per-test store root.
    """
    return redirect_store_roots(monkeypatch, tmp_path / "pane_logs")


@pytest.fixture(autouse=True)
def _windows_role_scripts_run_their_cmd_twin(monkeypatch):
    """On Windows, a test that execs a generated role script (``<run>/bin/coder``, ``bin/train``,
    a crew's ``bin/<token>``) runs its ``.cmd`` twin — exactly the command a Windows briefing
    names (``common.role_cli.role_command``). Windows cannot exec the extensionless ``#!/bin/sh``
    launcher (``WinError 193``), and ~190 call sites spell the POSIX path. A no-op elsewhere:
    Linux and macOS exec the POSIX launcher as-is."""
    from observatory.platform import current_os
    if current_os() != "windows":
        return
    import os
    import subprocess

    real = subprocess.Popen

    class _Popen(real):
        def __init__(self, args, *a, **kw):
            if isinstance(args, (list, tuple)) and args:
                head = os.fspath(args[0])
                if not os.path.splitext(head)[1] and os.path.isfile(head + ".cmd"):
                    args = [head + ".cmd", *args[1:]]
            super().__init__(args, *a, **kw)

    monkeypatch.setattr(subprocess, "Popen", _Popen)


@pytest.fixture(autouse=True)
def _isolated_calibration_slot(tmp_path, monkeypatch):
    """Per-test redirect of the departure calibration-error slot (autouse).

    A stored calibration CLEARS the open "needs calibration" slots for its runtime
    (``panel_error.clear_calibrated``), and ~25 calibrate tests store — so without this a plain
    suite run would delete the operator's LIVE ``calibration_error*.json``. A test that points
    ``OBSERVATORY_TRAIN_CALIBRATION_FILE`` at its own file simply overrides this."""
    monkeypatch.setenv("OBSERVATORY_TRAIN_CALIBRATION_FILE",
                       str(tmp_path / "calibration_slot" / "calibration_error.json"))


@pytest.fixture(autouse=True)
def _no_loop_engine_holds():
    """Each test starts with no Loop Engine NOT DELIVERED hold (autouse).

    ``loop_engine.sender`` keeps, per pane id, the word it typed that was not delivered and
    types nothing more into that pane until its box is seen clear (card 2026-11-28). That is
    process state, and tests reuse pane ids (``p1``, ``fake-claude``) — one test's hold must not
    refuse the next test's send."""
    from loop_engine import sender
    sender._unresolved.clear()
    sender._said_pending.clear()
    yield
    sender._unresolved.clear()
    sender._said_pending.clear()


@pytest.fixture(scope="session")
def _empty_vendor_home(tmp_path_factory):
    return tmp_path_factory.mktemp("vendor_home")


@pytest.fixture(autouse=True)
def _isolated_vendor_home(_empty_vendor_home, monkeypatch):
    """Per-test redirect of the vendor transcript root (autouse) to an empty folder.

    ``chat_history.vendor_ingest`` globs each CLI's transcripts under the user's home. Without
    this, every ``report_vendor_state`` call in the suite read the operator's real sessions
    (2,152 files, ~21 s a call, growing daily) and its result depended on what was on this
    machine. A test that needs a corpus plants one and points ``OBSERVATORY_VENDOR_HOME`` at it."""
    monkeypatch.setenv("OBSERVATORY_VENDOR_HOME", str(_empty_vendor_home))


@pytest.fixture(autouse=True)
def _isolated_attachment_store(tmp_path, monkeypatch):
    """Per-test redirect of the screenshot attachment store (autouse): an upload exercised by a
    test must never land in the operator's ``~/.local/share/agent-observatory/attachments``."""
    monkeypatch.setenv("OBSERVATORY_ATTACHMENTS_DIR", str(tmp_path / "attachments"))


@pytest.fixture(autouse=True)
def _drain_chat_write_pool(_isolated_store_per_test):
    """Finalizer: flush endpoint-submitted chat writes before the per-test redirect lifts.

    /api/session_log's on-view sync and the send route submit store writes to
    ``api.pane_live._CHAT_WRITE_POOL`` (fire-and-forget). A barrier future here forces
    anything a test submitted to COMPLETE while that test's redirect is still active —
    the write lands in the right tmp store instead of leaking into the next test's (or,
    pre-isolation, into the live store — the K0/`-pid:4242` leak). Best-effort: a missing
    pool or a wedged worker must not fail the test.
    """
    yield
    try:
        from api import pane_live

        pane_live._CHAT_WRITE_POOL.submit(lambda: None).result(timeout=30)
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _clear_agent_process_memo_per_test():
    """Per-test clear of transcript's addr-keyed agent-process memo (belt-and-suspenders).

    The memo (``observatory.transcript.agent_process_for``, PERF card 2026-07-27_0002)
    has a 1s TTL, so two tests within the same second could otherwise share a cached
    ``(pid, kind)`` across their monkeypatches. The raw ``_agent_process`` stays
    uncached, so this is only about the wrapper.
    """
    from observatory import transcript

    transcript.clear_agent_process_memo()
    yield
    transcript.clear_agent_process_memo()


@pytest.fixture(autouse=True)
def _reset_close_state_per_test():
    """Per-test reset of capacity card 2's close claims and sealed-pane marks
    (``chat_history.pane_lifecycle``). They are process state keyed by pane id, and tests reuse
    ids (``%18`` is closed by several): a mark left by one test would refuse another's close as
    "no longer exists". ptyd itself never reuses an id."""
    from chat_history import pane_lifecycle

    pane_lifecycle._reset_close_state()
    yield
    pane_lifecycle._reset_close_state()


@pytest.fixture(autouse=True)
def _reset_shared_status_caches_per_test():
    """Per-test reset of the capacity card's module-level caches (2026-11-20_0001).

    ``/api/terminals`` reuses one shared build for ~1 s and the status lane keeps a per-pane ledger
    cursor; both are process state, so a test's
    stubs must not be answered from the previous test's build. Within a test they behave exactly
    as in production (the focused tests in ``tests/test_capacity_quick_wins.py`` pin them).
    """
    from api import pane_live
    from observatory import holo_terminal

    pane_live._reset_terminals_shared()
    holo_terminal._LEDGER_CURSORS.clear()
    yield
    pane_live._reset_terminals_shared()
    holo_terminal._LEDGER_CURSORS.clear()


#: Modules whose tests drive the REAL arena: a bwrap jail, a live model server on :8090, and in
#: two cases a full agent run (test_ha_s_g asks the model to write a Snake game, timeout=400).
_ARENA_MODULE_PREFIX = "test_ha_s_"

#: (The live-suite lane is marked at the ITEM level, in the modules themselves — see
#: `pytest.mark.live_suite` beside each `skipif(not _up())` / `requires_ptyd`. Keying it on the
#: MODULE, as the first version did, deselected 54 OFFLINE tests from the documented gate:
#: `test_conveyor_paneworks.py` alone contributed 49 of the lane's 70 while exactly ONE of its
#: tests drives a real pane. A lane is a property of a TEST, not of the file it lives in.)


def pytest_collection_modifyitems(items):
    """Auto-apply the ``arena`` marker to the real-jail/real-model modules.

    Marked by collection hook rather than a ``pytestmark`` line in each of the eight
    ``test_ha_s_*.py`` files: those already carry skipif marks (one as a list, the rest as a bare
    expression), so hand-editing them is eight fiddly edits plus a ninth every time an arena file
    is added — and a forgotten one silently rejoins the default lane, which is exactly the cost
    this marker exists to avoid.

    WHY THE LANE EXISTS: these tests dominated the runtime — 174s of a 490s suite, with a single
    one at 137s — and they are the only tests that CANNOT be parallelised. They contend for one
    GPU and one :8090 server, so running them concurrently is slower than serial, not faster.
    Default runs deselect them (see pytest.ini addopts); run them deliberately with `-m arena`
    when the model server is up.
    """
    for item in items:
        module = item.nodeid.split("/")[-1].split("::")[0]
        if module.startswith(_ARENA_MODULE_PREFIX):
            item.add_marker(pytest.mark.arena)
    _slow_files_first(items)


#: Files that take 15 s or more on one worker (measured 2026-11-22), started FIRST. pytest.ini
#: passes `--no-loadscope-reorder`, so xdist hands files out in collection order; its default
#: order is by test COUNT, which put a 3-test, 41 s file at the back of the queue and left the
#: other workers idle while it ran. Order only: a name that goes stale costs speed, never a result.
_SLOW_FIRST = ("test_cli_corpus_replay.py", "test_popup_guard_real_ptyd.py",
               "test_ledger_consumer.py", "test_conveyor_loop.py", "test_live_panels_cdp.py",
               "test_opencode_delivery_geometry.py", "test_engine_c.py")


def _slow_files_first(items):
    rank = {name: i for i, name in enumerate(_SLOW_FIRST)}
    # A stable sort: within a file, and among all other files, the order is unchanged.
    items.sort(key=lambda item: rank.get(item.nodeid.split("::")[0].rsplit("/", 1)[-1],
                                         len(_SLOW_FIRST)))


@pytest.fixture(scope="session", autouse=True)
def _live_pane_logs_guard():
    """THE regression pin: the live pane_logs store is byte-identical across the run.

    Fingerprints ``<SUITE_ROOT>/pane_logs`` before the first test and after the last;
    any added/removed/changed file fails the suite at teardown. The redirect fixtures
    make this pass structurally; the guard is what keeps a FUTURE escape (a subprocess
    with a scrubbed env, a hardcoded path, a new write lane) from silently recreating
    the run-0001 incident.
    """
    live = live_store_root()
    before = store_fingerprint(live)
    known = store_entity_ids(before)
    yield
    after = store_fingerprint(live)
    # Byte-identity was the original pin and it is the right INTENT, but it is not a fact the
    # suite controls: the observatory is normally RUNNING while the suite runs, and its sweep
    # writes to this same store — appending to a live pane's log, rewriting a coordinator
    # record, retiring a pane into ``closed/``. That produced one spurious teardown failure per
    # xdist worker on every run (four at the project's ``-n 4``), all of them naming the
    # operator's own live panes. A guard that cries on every run is one nobody reads, which is
    # how a real escape would have slipped past it.
    #
    # So the comparison is now by AUTHORSHIP rather than by byte: changes about ids the store
    # already held are the service working on its own panes; a new id — the shape of the
    # 2026-07-25_0004 escape, which minted ``K0``/``%4``/``T2`` — still fails. See
    # ``store_guard.unexplained_changes`` for why that split is sound.
    unexplained = unexplained_changes(before, after, known_ids=known)
    assert not unexplained, (
        f"a test WROTE INTO THE LIVE pane_logs store ({live}) — the suite must be "
        f"isolated from it (see tests/conftest.py store isolation).\n"
        "These changes cannot be the live observatory working on panes it already had:\n  "
        + "\n  ".join(unexplained)
        + "\n\nFull diff (includes live-service churn, which is expected and not a failure):\n"
        + fingerprint_diff(before, after)
    )


@pytest.fixture(autouse=True)
def _no_verdict_ask_quiet_window(monkeypatch):
    """Pin the gate's verdict-ask quiet window to zero for every test (autouse).

    In production a gate that logged without a verdict must sit quiet for
    ``CREW_VERDICT_ASK_QUIET_S`` (10 min) before the engine asks for one. Most engine tests drive
    a REAL clock and script the gate to answer that ask, so the production default would park
    each of them for ten minutes. Tests of the window itself set the value explicitly.
    """
    from observatory import config
    monkeypatch.setattr(config, "CREW_VERDICT_ASK_QUIET_S", 0.0)


@pytest.fixture(autouse=True)
def _reset_ledger_consumer_process_state():
    """The ledger consumer keeps module-level caches; drop them between tests (autouse).

    They are process-local by design — an instance memo, error streaks, an activity clock — and
    nothing cleared them, so one test's pane could make another test's pane look already-seen. An
    audit hit a real-ptyd paste test failing 1 run in 3 and had to rule this out by hand.

    Driven from the module's own ``_PROCESS_LOCAL_DICTS`` so a cache added later is covered here
    without anyone remembering to come back.
    """
    from chat_history import ledger_consumer
    ledger_consumer.reset_process_state()
    yield
    ledger_consumer.reset_process_state()


#: HOME as the RUN started with it. The Windows shim below redirects ``~`` only when a test has
#: CHANGED HOME — a runner-provided HOME (Git Bash's ``/c/Users/x``) must not bend every ``~``.
_HOME_AT_START = __import__("os").environ.get("HOME")


@pytest.fixture(autouse=True)
def _faked_home_is_home_on_windows(monkeypatch):
    """Tests fake the operator's home with ``monkeypatch.setenv("HOME", ...)``. POSIX
    ``expanduser`` reads HOME; Windows' reads USERPROFILE and IGNORES HOME, so there a faked
    home silently resolved to the runner's real one and every "~/repo" fixture missed. On
    Windows only, ``~`` follows HOME when it is set, as it does on POSIX. A no-op elsewhere —
    the product itself is untouched and keeps USERPROFILE on Windows."""
    import os
    if os.name != "nt":
        return
    import ntpath
    real = ntpath.expanduser

    def expanduser(path):
        p, home = os.fspath(path), os.environ.get("HOME")
        if (home and home != _HOME_AT_START and isinstance(p, str)
                and (p == "~" or p.startswith(("~/", "~\\")))):
            return home + p[1:]
        return real(path)

    monkeypatch.setattr(ntpath, "expanduser", expanduser)


#: Where agent CLIs get installed, written out by hand — deliberately NOT
#: ``config.known_bin_dirs()``: "is this CLI installed?" must be answered independently of the
#: resolver under test, or a broken resolver reads as "not installed" and its test skips.
_CLI_INSTALL_GLOBS = ("~/.local/bin", "~/.nvm/versions/node/*/bin", "~/.volta/bin", "~/.bun/bin",
                      "~/.npm-global/bin", "~/.npm/bin", "~/.cargo/bin", "~/.kimi-code/bin",
                      "~/.grok/bin", "~/.opencode/bin", "/usr/local/bin", "/opt/homebrew/bin",
                      "/usr/bin", "%APPDATA%/npm", "~/AppData/Roaming/npm")


def _cli_installed(name: str) -> bool:
    import glob
    import os
    import shutil
    if shutil.which(name):
        return True
    exts = [""] + [e for e in (os.environ.get("PATHEXT") or "").split(os.pathsep) if e]
    for pattern in _CLI_INSTALL_GLOBS:
        expanded = os.path.expandvars(os.path.expanduser(pattern))
        if "%" in expanded:
            continue
        for d in glob.glob(expanded):
            if any(os.path.isfile(os.path.join(d, name + ext)) for ext in exts):
                return True
    return False


@pytest.fixture
def cli_installed():
    """``cli_installed(name)`` — is that agent CLI installed on this machine, by a check that
    does not use the resolver (PATH, then a hand-written list of install dirs)."""
    return _cli_installed


@pytest.fixture
def posix_tty():
    """Skip where there is no POSIX tty. The in-process ``real_ptyd`` fixtures run ptyd's REAL
    pane with ``/bin/cat`` behind a kernel line discipline (canonical mode, echo, ^C) — the
    behaviour those ledger tests assert. Windows has no ``/bin/cat`` and ConPTY has no line
    discipline, so there the tests cannot mean what they say; macOS runs them."""
    import os
    if os.name == "nt":
        pytest.skip("needs a POSIX tty: ptyd's real pane running /bin/cat under a line discipline")


@pytest.fixture
def drive_send(monkeypatch):
    """Run the REAL send route with the store's answer forced; return ``(response, rescue_calls)``.

    Phase 5 item 3 is a WIRING defect — the route discarded what the store told it — and the two
    tests that covered it were both source-parsing tests that a plausible edit walks straight past.
    This is what replaced them, and it is shared because both of them need the same three seams:
    the delivery, the store's refusal, and the rescue. Everything between those is shipped code, so
    a test written on this fixture fails when the ROUTE changes rather than when a name does.

    Not autouse, and it patches nothing until a test asks for it.
    """
    import asyncio
    import json

    def _run(*, logged, rescued=True, seq=5):
        from api import pane_actions
        from chat_history import ingress, ledger_consumer, store
        from observatory import actions

        monkeypatch.setattr(actions, "send_to_pane_by_id", lambda pane_id, **kw: {
            "ok": True, "sent": True, "session_started_at": 101.0,
            "input_events": [{"source": ingress.SENDBOX, "text": "the turn that is refused",
                              "seq": seq, "at": 1.0}]})
        monkeypatch.setattr(store, "resolve_pane", lambda pane_id: {"pane_id": pane_id, "pid": 7})
        monkeypatch.setattr(store, "append_user_message", lambda pane, text, **kw: dict(logged))
        monkeypatch.setattr(pane_actions, "_pane_row_for",
                            lambda pane_id: {"pane_id": pane_id, "pid": 7, "created_at": 100.0})
        calls = []

        def _queue(pane, turn, started):
            calls.append((pane, turn, started))
            return rescued

        monkeypatch.setattr(ledger_consumer, "queue_refused_turn", _queue)
        resp = asyncio.run(pane_actions.api_pane_send("p1", {"pane_id": "p1", "text": "hi",
                                                            "enter": True}))
        return json.loads(resp.body), calls

    return _run


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session, exitstatus):
    """At the end of a pytest-xdist WORKER, name and stop any child process the tests left
    running.

    A leaked child can keep the worker's pipes open, and the controller then waits for an EOF that
    never comes: the Windows CI suite ran every test and then hung until the job's one-hour limit
    (2026-12-14), and the runner's cleanup found an orphaned python process. Nothing a test
    started should outlive the session; printing each one names the leak in the CI log so it can
    be fixed at the test that made it. Only inside a worker, whose own children are all test
    processes — the controller's children are the workers themselves.
    """
    if not hasattr(session.config, "workerinput"):
        return
    try:
        import psutil
        left = psutil.Process().children(recursive=True)
    except Exception:  # noqa: BLE001 — a reaper that cannot look must not fail the run
        return
    for proc in left:
        try:
            cmd = " ".join(proc.cmdline())[:300]
        except Exception:  # noqa: BLE001
            cmd = "?"
        sys.stderr.write(f"[test leak] stopping pid {proc.pid} left running by the tests: {cmd}\n")
    for proc in left:
        try:
            proc.kill()
        except Exception:  # noqa: BLE001 — already gone
            pass
    if left:
        psutil.wait_procs(left, timeout=5)


@pytest.fixture
def strict_unknown(monkeypatch):
    """The pop-up guard's STRICT mode: every unknown screen refuses and holds, as it did before
    the owner rule of 2026-12-15 (``popups.UNKNOWN_BLOCKS``). The tests written for that mode use
    it, so the switch back stays tested; the default rule is tested in
    ``test_popup_guard_owner_rule.py``."""
    from common import popups
    monkeypatch.setattr(popups, "UNKNOWN_BLOCKS", True)
