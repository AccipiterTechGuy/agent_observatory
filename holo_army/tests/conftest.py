"""Shared REAL-test scaffolding for the HA-T-* suite.

House rule (briefing + INTEGRATION_PLAN §0): every HA-T-* test hits the REAL model on
``http://127.0.0.1:8090/v1`` and uses real throwaway git repos — NO model / fs / pane mocks.
This module gives the suite the two primitives the BUILD_PLAN assumes:

  * ``repo_fixture``       — factory fixture making a throwaway git repo under
                             ``sandbox/ha_test_<uuid>/`` (real ``git init`` + commit), auto-removed.
  * ``model_turn``         — helper that drives the live ``:8090`` model at low temperature for
                             determinism. It is a real round-trip — NEVER a canned reply.
  * ``require_live_model`` — fixture that skips a test when the server is unreachable, and hands
                             back the live :class:`Caps` so a test can branch on the FLOOR/CEILING
                             route the served model actually takes.

These are deliberately thin: the behaviour under test lives in ``wavefront/``; this file only removes
boilerplate from the per-section HA-T tests the coder lands.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from holo_army.wavefront.model import caps as caps_mod
from holo_army.wavefront.model import client as mc

# The one endpoint the whole harness (and its tests) talk to.
BASE_URL = "http://127.0.0.1:8090/v1"

# Throwaway repos live here; gitignored, wiped per test.
SANDBOX = Path(__file__).resolve().parent.parent / "sandbox"

# The sibling observatory package (real ptyd spawn + cross-pane actions). Made importable so the
# cross-pane HA-T tests (HA-0.8 / HA-0.9 / HA-0.DEMO) can drive the REAL ptyd, never a mock.
# APPENDED (not inserted) so holo_army's own ``tests`` package still shadows the observatory's
# ``tests/`` — only the top-level ``observatory`` package is what we want from that root.
_SUITE_ROOT = Path(__file__).resolve().parents[2]
_OBS_PKG = _SUITE_ROOT / "agent_observatory"
if _OBS_PKG.is_dir() and str(_OBS_PKG) not in sys.path:
    sys.path.append(str(_OBS_PKG))


def ptyd_up() -> bool:
    """True iff the real ptyd daemon answers /health (so the cross-pane tests can spawn)."""
    try:
        from observatory import ptyd_client  # type: ignore
        return bool(ptyd_client.health().get("ok"))
    except Exception:
        return False


@pytest.fixture
def require_ptyd():
    """Skip a cross-pane test if the real ptyd daemon isn't reachable; else yield ``ptyd_client``.

    Also guarantees the spawn cwd EXISTS. A ptyd spawn is rejected outright (`cwd does not exist`)
    when the configured wavefront workspace is missing — which is the default state of a FRESH
    WORKTREE, because that directory is gitignored scratch and therefore never checked out. Creating
    it is idempotent and touches nothing tracked.
    """
    if not ptyd_up():
        pytest.skip("ptyd daemon not reachable (suite :8132 / standalone :8122)")
    _ensure_spawn_cwd()
    from observatory import ptyd_client  # type: ignore
    return ptyd_client


def _ensure_spawn_cwd() -> None:
    """Create the directory a wavefront pane spawns into, if it isn't there yet. Never raises."""
    try:
        from observatory import actions  # type: ignore
        Path(actions._wavefront_workspace_cwd()).mkdir(parents=True, exist_ok=True)
    except Exception:  # noqa: BLE001 — a resolve hiccup must not break collection
        pass


@pytest.fixture
def require_wavefront_binary():
    """Skip a pane test when the `wavefront` console script is absent from the running venv's bin.

    The spawned child execs `wavefront` off the spawn env's PATH, which the pane tests seed from
    ``Path(sys.executable).parent``. Under an ad-hoc runner (e.g. `uv run --with …`) that bin has no
    such script, so the child dies instantly and the test fails for a reason that has nothing to do
    with the code under test. A missing prerequisite is a SKIP here, exactly as with ptyd and :8090 —
    in the project venv, where the script is installed, the test runs and asserts in full.
    """
    if not (Path(sys.executable).parent / "wavefront").exists():
        pytest.skip(
            f"`wavefront` console script not installed in {Path(sys.executable).parent} — "
            "run the suite from the project venv (holo_army/.venv) for the real-pane tests"
        )



@pytest.fixture
def wavefront_from_this_checkout(monkeypatch):
    """Make a ptyd-spawned wavefront pane import THIS checkout's ``holo_army``.

    The venv's ``wavefront`` script resolves ``holo_army`` through a ``.pth`` that names the MAIN
    checkout, so from a worktree a pane test rendered main's code and could never see the change
    under test. ``spawn_wavefront_pane`` builds the child env from ``os.environ`` (ptyd keeps
    PYTHONPATH), and PYTHONPATH outranks site-packages — so prepending this suite root here makes
    the pane run this checkout. Pair it with :func:`assert_pane_runs_this_checkout`.
    """
    prev = os.environ.get("PYTHONPATH", "")
    monkeypatch.setenv("PYTHONPATH", str(_SUITE_ROOT) + (os.pathsep + prev if prev else ""))
    return _SUITE_ROOT


def assert_pane_runs_this_checkout(ptyd_client, sid: str) -> None:
    """Prove the spawned pane's ``holo_army`` is this checkout's: the child's REAL environment
    (``/proc/<pid>/environ`` — ptyd's session listing redacts env) resolves the renderer module
    under this suite root with the same interpreter, PYTHONPATH and cwd as the child."""
    import time
    sess = ptyd_client.get_session(sid) or {}
    pid = sess.get("pid")
    if not Path(f"/proc/{pid}").exists():
        pytest.skip("no /proc/<pid> here — cannot read the pane child's real env")
    env: dict = {}
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:   # empty until the forked child has exec'd `wavefront`
        try:
            raw = Path(f"/proc/{pid}/environ").read_bytes()
            cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            raw = cmdline = b""
        if raw and b"wavefront" in cmdline:
            env = dict(kv.split("=", 1) for kv in raw.decode(errors="replace").split("\0")
                       if "=" in kv)
            break
        time.sleep(0.2)
    assert str(_SUITE_ROOT) in env.get("PYTHONPATH", "").split(os.pathsep), (
        "the pane child's env does not put this checkout on PYTHONPATH", env.get("PYTHONPATH"))
    probe = subprocess.run(
        [sys.executable, "-c", "import holo_army.wavefront.tui.render as r; print(r.__file__)"],
        env={**os.environ, "PYTHONPATH": env["PYTHONPATH"]}, cwd=sess.get("cwd") or None,
        capture_output=True, text=True, timeout=30)
    resolved = Path(probe.stdout.strip()).resolve()
    assert resolved.is_relative_to(_SUITE_ROOT.resolve()), (
        f"the pane would render {resolved}, not this checkout ({_SUITE_ROOT})", probe.stderr)


def pane_transcript_root(ptyd_client, sid: str) -> str:
    """The pane's managed sessions root: ``spawn_wavefront_pane`` hands the soldier its own root
    (WAVEFRONT_SESSIONS_ROOT, kept by ptyd as the session's ``transcript_path``) — the transcript
    is never under ``<cwd>/sessions``. Read it while the session is alive (a killed one is gone)."""
    return (ptyd_client.get_session(sid) or {}).get("transcript_path") or ""


def transcript_events(root: str, read_events) -> list:
    """The events of the root's one ``<session id>/transcript.jsonl`` (newest), [] if none yet."""
    hits = sorted(Path(root).glob("*/transcript.jsonl"),
                  key=lambda p: p.stat().st_mtime_ns) if root else []
    return read_events(hits[-1]) if hits else []


# --------------------------------------------------------------------------- model helpers
def server_up() -> bool:
    """True iff the live model answers /props+/models (so a model id resolves)."""
    try:
        return caps_mod.probe(BASE_URL).model is not None
    except Exception:
        return False


@pytest.fixture(scope="session")
def require_live_model():
    """Skip the test if :8090 is down; otherwise yield the live caps probe.

    Tests branch on ``caps.native_tools`` to assert the route the SERVED model actually takes
    (gemma/qwen → CEILING; a no-parser family → FLOOR). The route is read, never assumed.
    """
    if not server_up():
        pytest.skip("live model not reachable on :8090")
    return caps_mod.probe(BASE_URL)


@pytest.fixture(scope="session")
def require_fit_model(require_live_model):
    """Like ``require_live_model`` but ALSO skips when the served model is too small to do real
    BUILD work — a ~4B model is NOT fit for this system (it emits unusable code / rubber-stamps).
    Use this for build-QUALITY tests; keep ``require_live_model`` for harness-mechanics tests that
    are meant to run on a small model. See ``holo_army.wavefront.config.model_fit_for_crew``."""
    from holo_army.wavefront import config as _fcfg
    caps = require_live_model
    if not _fcfg.model_fit_for_crew(caps.model):
        pytest.skip(f"UNFIT MODEL: served model {caps.model!r} is below the crew-build bar "
                    "(a ~4B is not fit for this system) — load a qwen-32B-class model")
    return caps


def model_turn(messages, tools=None, tool_choice=None, *,
               temperature: float = 0.0, max_tokens: int = 512,
               base_url: str = BASE_URL, model: str | None = None) -> mc.Reply:
    """One REAL round-trip to the live model. Low temp for determinism — but a genuine reply.

    Returns the parsed :class:`holo_army.wavefront.model.client.Reply`. Mirrors HA-T-0.1's tolerant call:
    if the server rejects ``tool_choice="required"`` we retry once with plain auto (still real).
    """
    c = mc.Client(base_url=base_url, model=model)
    try:
        return c.complete(messages, tools=tools, tool_choice=tool_choice,
                          temperature=temperature, max_tokens=max_tokens)
    except Exception:
        if tool_choice is None:
            raise
        return c.complete(messages, tools=tools,
                          temperature=temperature, max_tokens=max_tokens)


# --------------------------------------------------------------------------- repo helpers
def _git(repo: Path, *args: str) -> str:
    """Run a git command in *repo* with a pinned local identity (no global config needed)."""
    out = subprocess.run(
        ["git", "-C", str(repo),
         "-c", "user.name=wavefront-test", "-c", "user.email=wavefront@test.local",
         "-c", "commit.gpgsign=false", *args],
        capture_output=True, text=True, check=True,
    )
    return out.stdout


def _make_repo(files: dict[str, str] | None = None, *, init_commit: bool = True) -> Path:
    """Create a real throwaway git repo, seed *files*, commit once. Returns its path."""
    SANDBOX.mkdir(parents=True, exist_ok=True)
    repo = SANDBOX / f"ha_test_{uuid.uuid4().hex[:12]}"
    repo.mkdir()
    _git(repo, "init", "-q")
    for rel, content in (files or {}).items():
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    if init_commit and files:
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "seed")
    return repo


@pytest.fixture
def repo_fixture():
    """Factory: ``make(files={...})`` -> throwaway git repo Path. All repos wiped at teardown.

    Example::

        def test_x(repo_fixture):
            repo = repo_fixture({"README.md": "hello\\n"})
            ...
    """
    created: list[Path] = []

    def make(files: dict[str, str] | None = None, *, init_commit: bool = True) -> Path:
        repo = _make_repo(files, init_commit=init_commit)
        created.append(repo)
        return repo

    yield make

    for repo in created:
        shutil.rmtree(repo, ignore_errors=True)
