"""test_boot_resume.py — crew/service.py resume() scenarios (SPEC_PANE_RECORDER §14).

Fakes only; tmp crew_runs. resume() reconstructs a crew's runner after an obs restart and
NEVER auto-drives any engine (S7 — the one preset that rode engine B's SU-led auto-drive —
was retired; see crew/presets.py). drive.* are spied to PROVE resume() itself sends ZERO
keystrokes (R9), for every engine code including a legacy "B" crew.md left over from before
the retirement (unknown/retired codes must degrade, never raise or auto-drive).

Covers: every engine (A, legacy B, R) -> reconstructed-only + log, zero drive calls, zero
task started; status done/aborted skipped (auto-resume task); running-no-live-panes skipped;
resume exception isolated; knob off -> zero calls; send_pair regression (R14 — handled in
test_crew_*).
"""
from __future__ import annotations

import asyncio

import pytest

from observatory import config
from crew import manifest, service
from crew.models import CrewState, CrewMember, RUNNING, DONE


@pytest.fixture
def crew_env(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    return tmp_path


@pytest.fixture
def drive_spy(monkeypatch):
    """Spy every drive.* keystroke entry point; resume() must call NONE of them (R9)."""
    calls = {"brief": 0, "prepare_pane": 0, "nudge": 0, "close": 0}

    async def _brief(*a, **k):
        calls["brief"] += 1
        return {"ok": True}

    async def _prepare(*a, **k):
        calls["prepare_pane"] += 1
        return {"ok": True}

    async def _nudge(*a, **k):
        calls["nudge"] += 1
        return {"ok": True}

    async def _close(*a, **k):
        calls["close"] += 1
        return {"ok": True}

    monkeypatch.setattr(service.drive, "brief", _brief)
    monkeypatch.setattr(service.drive, "prepare_pane", _prepare)
    monkeypatch.setattr(service.drive, "nudge", _nudge)
    monkeypatch.setattr(service.drive, "close", _close)
    monkeypatch.setattr(service.drive, "pane_exists", lambda pid: True)
    return calls


@pytest.fixture
def stub_run(monkeypatch):
    """Stub CrewRunner.run so a (hypothetically) resumed crew starts ONE harmless task."""
    started = {"n": 0}

    async def _run(self):
        started["n"] += 1
        return self.state.status

    monkeypatch.setattr(service.CrewRunner, "run", _run)
    return started


def _make_crew(tmp, *, engine="A", status=RUNNING, order=("SU", "CO")):
    members = {c: CrewMember(role=c, pane_id=f"%{i}", name="claude")
               for i, c in enumerate(order)}
    st = CrewState(
        crew_id="2026-06-12_0001", engine=engine, preset="S5",
        goal="resume me", order=list(order), members=members, status=status,
        workspace=str(tmp / "ws"), created_at="2026-06-12T12:00:00+03:00",
    )
    manifest.init_crew(st)
    return st


def _log_text(crew_id):
    return manifest.log_path(crew_id).read_text(encoding="utf-8")


# ---- every engine -> reconstructed only, zero drive calls, zero task ------

@pytest.mark.parametrize("engine,order", [
    ("A", ("SU", "CO")),
    ("R", ("RS#1", "RS#2", "SY")),
    # legacy: a crew.md written before S7's retirement can still record engine "B" — it must
    # degrade to reconstruct-only exactly like any other engine, never auto-drive.
    ("B", ("SU", "CO")),
])
def test_resume_reconstructs_only_never_auto_drives(
        crew_env, drive_spy, stub_run, monkeypatch, engine, order):
    st = _make_crew(crew_env, engine=engine, order=order)
    reg = service.CrewRegistry()
    res = asyncio.run(reg.resume(st.crew_id))
    assert res == {"ok": True, "resumed": False, "reconstructed": True}
    assert reg.crews[st.crew_id].task is None     # NO task started
    assert drive_spy == {"brief": 0, "prepare_pane": 0, "nudge": 0, "close": 0}
    assert f"engine {engine} reconstructed after restart" in _log_text(st.crew_id)
    assert "NOT auto-driven" in _log_text(st.crew_id)


# ---- no such crew ----------------------------------------------------------

def test_resume_unknown_crew(crew_env):
    reg = service.CrewRegistry()
    res = asyncio.run(reg.resume("2026-01-01_9999"))
    assert res == {"ok": False, "error": "no such crew"}


# ---- the app.py boot auto-resume task --------------------------------------

def test_autoresume_skips_non_running_and_no_live_panes(crew_env, monkeypatch):
    """_crew_autoresume only resumes status==running crews that have >=1 live pane (§7c)."""
    import importlib
    appmod = importlib.import_module("app")

    done_crew = _make_crew(crew_env, status=DONE)
    # a running crew whose panes are NOT in the live set -> left untouched
    running_dead = CrewState(
        crew_id="2026-06-12_0002", engine="A", preset="S5", goal="g",
        order=["SU", "CO"], members={"SU": CrewMember(role="SU", pane_id="%dead1"),
                                      "CO": CrewMember(role="CO", pane_id="%dead2")},
        status=RUNNING, workspace=str(crew_env / "ws2"),
        created_at="2026-06-12T12:00:00+03:00")
    manifest.init_crew(running_dead)

    monkeypatch.setattr(config, "CREW_AUTORESUME", True)
    # ptyd "reachable" with NO live sessions matching either crew
    monkeypatch.setattr(appmod.holo_terminal.ptyd_client, "health", lambda: {"ok": True})
    monkeypatch.setattr(appmod.holo_terminal.ptyd_client, "list_sessions",
                        lambda: [{"id": "%unrelated"}])

    resumed = {"ids": []}

    class FakeReg:
        async def resume(self, cid):
            resumed["ids"].append(cid)
            return {"ok": True, "resumed": True}

    monkeypatch.setattr(appmod, "get_registry", lambda: FakeReg(), raising=False)
    # patch the lazily-imported get_registry in the crew package too
    import crew
    monkeypatch.setattr(crew, "get_registry", lambda: FakeReg())

    asyncio.run(appmod._crew_autoresume())
    # neither the done crew nor the no-live-panes crew should be resumed
    assert resumed["ids"] == []


def test_autoresume_knob_off_is_noop(crew_env, monkeypatch):
    import importlib
    appmod = importlib.import_module("app")
    monkeypatch.setattr(config, "CREW_AUTORESUME", False)
    called = {"health": 0}
    monkeypatch.setattr(appmod.holo_terminal.ptyd_client, "health",
                        lambda: called.__setitem__("health", called["health"] + 1) or {"ok": True})
    asyncio.run(appmod._crew_autoresume())
    assert called["health"] == 0   # returned before touching ptyd


def test_autoresume_ptyd_unreachable_no_crash(crew_env, monkeypatch):
    import importlib
    appmod = importlib.import_module("app")
    monkeypatch.setattr(config, "CREW_AUTORESUME", True)
    # Shrink the reachability wait to 0 via the knob (NOT by mocking time.monotonic — that
    # is asyncio's own clock and breaks the event loop). With wait=0 the deadline is already
    # past, so the loop runs zero/one iteration and falls to the warn+return path.
    monkeypatch.setattr(config, "CREW_AUTORESUME_PTYD_WAIT_S", 0.0)
    monkeypatch.setattr(appmod.holo_terminal.ptyd_client, "health", lambda: {"ok": False})
    asyncio.run(appmod._crew_autoresume())   # must return cleanly, no exception


def test_autoresume_resume_exception_isolated(crew_env, monkeypatch):
    """One crew's resume() raising must not abort the boot task (§10)."""
    import importlib
    appmod = importlib.import_module("app")
    st = _make_crew(crew_env, status=RUNNING)
    monkeypatch.setattr(config, "CREW_AUTORESUME", True)
    monkeypatch.setattr(appmod.holo_terminal.ptyd_client, "health", lambda: {"ok": True})
    monkeypatch.setattr(appmod.holo_terminal.ptyd_client, "list_sessions",
                        lambda: [{"id": "%0"}, {"id": "%1"}])   # SU/CO panes live

    class BoomReg:
        async def resume(self, cid):
            raise RuntimeError("injected resume failure")

    import crew
    monkeypatch.setattr(crew, "get_registry", lambda: BoomReg())
    # must not raise
    asyncio.run(appmod._crew_autoresume())
