"""An unready pane or an undelivered bootstrap is REPORTED, not slept on for 24 hours.

Regression cover for rework #2 of the 2026-08-15 R8 card. The bounded readiness/HELD signals
went onto ``ensure_role`` — the LAZY onboarding path — but a RESEARCH crew is never lazy
(``lazy_spawn = spawn_mode and eng in ("A", "C") and not research``), so every R8/R9 crew is
onboarded eagerly by ``send_pair``. That path:

  * threw ``prepare_pane``'s verdict away, so "the input box never confirmed ready" was never said;
  * read ``brief``'s ``ok: true`` as success and set ``briefed = True`` even when the reply said
    ``submitted: false`` — i.e. the bootstrap was still visibly sitting in the composer;
  * returned ``blocked: []``, after which Engine R's all-aboard polled the join line for
    ``CREW_ALL_ABOARD_S`` (24h) and reported nothing until it expired.

That is the incident verbatim: a pane that renders, echoes, and never takes a message, with no
signal anywhere until the next day. The tests below are the auditor's own harness, asserted.

Both onboarding paths now share ONE implementation (``CrewRegistry._onboard_and_deliver``), so
they cannot drift apart again — the eager/lazy pair here pins that.
"""
from __future__ import annotations

import asyncio

import pytest

from crew import drive, manifest, service
from crew.models import CrewState, CrewMember, role_token
from observatory import config

CID = "2026-08-18_9001"

#: What `drive.brief` returns for a bootstrap PROVEN to be still sitting in the composer.
HELD = {"ok": True, "sent": True, "landed": True, "submitted": False, "held": True}
#: ...and for one it submitted.
SENT = {"ok": True, "sent": True, "landed": True, "submitted": True, "held": False}
#: ...and for a pane whose screen could not be read at all (nothing is proven either way).
UNREADABLE = {"ok": True, "sent": True, "landed": True, "submitted": False, "held": False}
#: A producer that does not report submission AT ALL. `ok` is then the only signal there is, and
#: it must keep meaning what it always meant — every crew test double predating this contract
#: returns this shape, and so does any caller that has not been taught the new keys.
LEGACY = {"ok": True, "sent": True}


@pytest.fixture
def crew_root(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    # raising=False so this module still RUNS against a build without the bounded-retry knob —
    # the point of these tests is to fail on their ASSERTIONS there, not to error in setup.
    monkeypatch.setattr(service.CrewRegistry, "_BOOTSTRAP_RETRY_S", 0.0, raising=False)
    return tmp_path


@pytest.fixture
def eager_r8(crew_root, monkeypatch):
    """A persisted EAGER R8 crew with two live panes — exactly what `crewctl start --preset R8`
    leaves behind, and exactly the auditor's repro shape."""
    st = CrewState(
        crew_id=CID, engine="R", preset="R8", goal="a topic",
        order=["RS#1", "RS#2"],
        members={"RS#1": CrewMember(role="RS#1", pane_id="pane-1", runtime="claude"),
                 "RS#2": CrewMember(role="RS#2", pane_id="pane-2", runtime="opencode")},
        workspace=str(crew_root / "ws"), created_at="2026-08-18T10:00:00+03:00")
    (crew_root / "ws").mkdir(parents=True, exist_ok=True)
    manifest.init_crew(st)
    with manifest.with_lock(CID):
        manifest.write_crew_md(st)
    monkeypatch.setattr(drive, "pane_exists", lambda pid: True)
    monkeypatch.setattr(service.CrewRegistry, "_ensure_task", lambda self, runner: None)
    return st


def _install(monkeypatch, *, ready: dict, briefs):
    """Drive both seams. `briefs` is one dict (always) or a PER-PANE sequence.

    Per-pane, not per-call: the two roles are onboarded concurrently, so a globally indexed
    script would hand a role whichever step the other one happened to reach first."""
    calls: list = []

    async def fake_prepare(pane_id, **kw):
        return dict(ready)

    async def fake_brief(pane_id, text):
        n = sum(1 for pid, _ in calls if pid == pane_id)
        calls.append((pane_id, text))
        if isinstance(briefs, list):
            return dict(briefs[min(n, len(briefs) - 1)])
        return dict(briefs)

    monkeypatch.setattr(drive, "prepare_pane", fake_prepare)
    monkeypatch.setattr(drive, "brief", fake_brief)
    return calls


def _log_body() -> list:
    text = (manifest.crew_dir(CID) / "log.md").read_text(encoding="utf-8")
    return [ln for ln in text.splitlines() if ln.strip() and not ln.startswith("#")]


def _send_pair(monkeypatch, *, ai=True):
    reg = service.CrewRegistry()
    runner = reg._reconstruct_runner(CID)
    assert runner is not None
    runner.is_ai = {c: ai for c in runner.state.order}
    monkeypatch.setattr(reg, "_reconstruct_runner", lambda cid: runner)
    return reg, runner, asyncio.run(reg.send_pair(CID))


# ------------------------------------------------------- the auditor's repro, asserted

def test_eager_r8_reports_a_held_bootstrap_instead_of_marking_it_briefed(eager_r8, monkeypatch):
    """THE REGRESSION. Pre-fix this returned briefed=[RS#1,RS#2], blocked=[], both members
    briefed=True and a HEADER-ONLY crew log."""
    _install(monkeypatch, ready={"ok": True, "ready": False, "reason": "echo_not_observed",
                                 "waited_s": 45}, briefs=HELD)
    _reg, runner, res = _send_pair(monkeypatch)

    assert res["briefed"] == [], "a bootstrap still in the composer is not a briefed role"
    assert sorted(res["blocked"]) == ["RS#1", "RS#2"]
    assert all(not m.briefed for m in runner.state.members.values()), (
        "an undelivered bootstrap must never mark the member briefed — a rebuilt runner would "
        "then skip it forever")

    body = "\n".join(_log_body())
    for tok in ("rs#1", "rs#2"):
        assert f"{tok}: input box never confirmed ready" in body, "readiness verdict was dropped"
        assert "echo_not_observed" in body, "the readiness REASON was dropped"
        assert f"{tok}: bootstrap is HELD in the composer" in body
        assert f"{tok}: bootstrap NOT delivered" in body
    assert "bootstrap undelivered for" in body


def test_a_held_bootstrap_is_not_re_delivered(eager_r8, monkeypatch):
    """Card 2026-11-28 (audit rework #1): an engine message gets ONE Enter. The bounded
    re-delivery this test used to pin resubmitted the leftover (a second Enter on it). A bootstrap
    still in the composer is now reported NOT DELIVERED, the member stays unbriefed, and no second
    delivery is made — even by a pane that would have taken a later one (the 2026-08-18 opencode
    case is reported, and finished by hand or by card send-gate-finish-the-train-s-own-send)."""
    calls = _install(monkeypatch, ready={"ok": True, "ready": True}, briefs=[HELD, HELD, SENT])
    _reg, runner, res = _send_pair(monkeypatch)
    assert sorted(res["blocked"]) == ["RS#1", "RS#2"] and res["briefed"] == []
    assert all(not m.briefed for m in runner.state.members.values())
    assert len(calls) == 2, f"expected ONE delivery per role, got {len(calls)} in total"
    body = "\n".join(_log_body())
    assert "bootstrap submitted on attempt" not in body
    assert "NOT DELIVERED: text still in the box" in body


def test_there_is_no_retry(eager_r8, monkeypatch):
    calls = _install(monkeypatch, ready={"ok": True, "ready": True}, briefs=HELD)
    _reg, _runner, res = _send_pair(monkeypatch)
    assert sorted(res["blocked"]) == ["RS#1", "RS#2"]
    assert getattr(service.CrewRegistry, "_BOOTSTRAP_TRIES", 0) == 1, "one delivery, no retry"
    assert len(calls) == 2, "delivery must stop after the one attempt per role"


def test_an_unreadable_pane_is_never_re_typed_and_never_called_briefed(eager_r8, monkeypatch):
    """Nothing is proven, and `drive._pending` holds no leftover, so typing again is how a prompt
    gets delivered TWICE — never done. Card 2026-11-28 (audit rework #2): a bootstrap NOT shown to
    be taken is NOT DELIVERED all the same — the member is not marked briefed."""
    calls = _install(monkeypatch, ready={"ok": True, "ready": True}, briefs=UNREADABLE)
    _reg, runner, res = _send_pair(monkeypatch)
    assert len(calls) == 2, "one delivery per role — an unreadable screen is not a retry signal"
    assert res["briefed"] == [] and sorted(res["blocked"]) == ["RS#1", "RS#2"]
    assert all(not m.briefed for m in runner.state.members.values())
    assert "bootstrap NOT DELIVERED: delivery could NOT be verified" in "\n".join(_log_body())


def test_a_clean_onboarding_stays_quiet(eager_r8, monkeypatch):
    """No false alarms: a healthy crew's log gains no failure lines at all."""
    calls = _install(monkeypatch, ready={"ok": True, "ready": True, "reason":
                                         "composer_echo_confirmed"}, briefs=SENT)
    _reg, runner, res = _send_pair(monkeypatch)
    assert len(calls) == 2 and res["blocked"] == []
    assert all(m.briefed for m in runner.state.members.values())
    body = "\n".join(_log_body())
    for noise in ("HELD", "NOT delivered", "never confirmed ready", "could NOT be verified"):
        assert noise not in body, f"a healthy onboarding must not log {noise!r}"


def test_a_producer_that_does_not_report_submission_is_unchanged(eager_r8, monkeypatch):
    """`submitted` ABSENT is "unknown", not "held" — it must not become a retry or a block.

    Every crew test double predating this contract returns a bare {ok, sent}, and so does any
    caller not yet taught the new keys. Reading that as "not delivered" would turn a working
    onboarding into three deliveries and a blocked role."""
    calls = _install(monkeypatch, ready={"ok": True, "ready": True}, briefs=LEGACY)
    _reg, runner, res = _send_pair(monkeypatch)
    assert len(calls) == 2, "one delivery per role"
    assert sorted(res["briefed"]) == ["RS#1", "RS#2"] and res["blocked"] == []
    assert all(m.briefed for m in runner.state.members.values())


def test_a_brief_that_refuses_outright_blocks_the_role(eager_r8, monkeypatch):
    """`brief` refusing (a composer holding someone else's unsubmitted prompt) is not a retry."""
    calls = _install(monkeypatch, ready={"ok": True, "ready": True},
                     briefs={"ok": False, "sent": False, "error": "composer still holds an "
                                                                 "unsubmitted prompt"})
    _reg, runner, res = _send_pair(monkeypatch)
    assert sorted(res["blocked"]) == ["RS#1", "RS#2"]
    assert len(calls) == 2, "a refusal is final, not something to hammer"
    assert all(not m.briefed for m in runner.state.members.values())


# --------------------------------------------- the lazy path shares the SAME implementation

def test_the_lazy_path_uses_the_same_onboarding(eager_r8, monkeypatch):
    """ensure_role and send_pair must not drift apart again — one helper, one behaviour."""
    seen = {}

    async def spy(self, state, code, ptr, *, is_ai):
        seen[code] = ptr
        return {"ok": True, "briefed": True, "attempts": 1, "reason": "submitted"}

    monkeypatch.setattr(service.CrewRegistry, "_onboard_and_deliver", spy)
    monkeypatch.setattr(drive, "prepare_pane",
                        lambda *a, **k: pytest.fail("onboarding must go through the helper"))
    reg = service.CrewRegistry()
    runner = reg._reconstruct_runner(CID)
    runner.is_ai = {c: True for c in runner.state.order}
    monkeypatch.setattr(reg, "_reconstruct_runner", lambda cid: runner)
    reg.crews[CID] = runner
    asyncio.run(reg.send_pair(CID))
    assert set(seen) == {"RS#1", "RS#2"}, "the eager path must call the shared helper"
    seen.clear()
    # ensure_role short-circuits on an already-briefed member (that is the point of `briefed`),
    # so clear it to reach the onboarding branch.
    runner.state.members["RS#1"].briefed = False
    asyncio.run(reg.ensure_role(runner, "RS#1"))
    assert set(seen) == {"RS#1"}, "the lazy path must call the same shared helper"


# ------------------------------------------- Engine R must not sit out all-aboard on it

def test_engine_r_fails_fast_when_a_bootstrap_never_landed(crew_root, monkeypatch):
    """The other half: an undelivered bootstrap means that role can NEVER join, so polling its
    join line for the rest of CREW_ALL_ABOARD_S (24h in production) hides the answer behind a
    timeout instead of reporting it."""
    from crew import research_workspace as rw
    from crew.engine_r import EngineR
    monkeypatch.setattr(config, "RESEARCH_MAIN_DIR", crew_root / "Research_main")
    monkeypatch.setattr(config, "CREW_POLL_S", 0.0)
    monkeypatch.setattr(config, "CREW_ALL_ABOARD_S", 86400.0)   # the production window
    plan = rw.prepare(CID, "a topic", {"RS#1": "claude", "RS#2": "opencode"})
    st = CrewState(crew_id=CID, engine="R", preset="R8", goal="a topic",
                   order=["RS#1", "RS#2"],
                   members={"RS#1": CrewMember(role="RS#1", pane_id="pane-1", briefed=True),
                            "RS#2": CrewMember(role="RS#2", pane_id="pane-2", briefed=False)},
                   workspace=plan.path, created_at="2026-08-18T10:00:00+03:00")
    manifest.init_crew(st)
    import subprocess
    subprocess.run([str(manifest.crew_dir(CID) / "bin" / role_token("RS#1")), "join"], check=True)

    eng = EngineR(st, is_ai={"RS#1": True, "RS#2": True})
    ticks = []
    eng.clock = lambda: len(ticks) * 1.0

    async def _sleep(_s):
        ticks.append(1)

    eng.sleep = _sleep
    assert asyncio.run(eng._wait_aboard()) is False
    assert len(ticks) <= 2, "it must not poll out the 24h window on a role that cannot join"
    body = "\n".join(_log_body())
    assert "bootstrap never reached rs#2" in body
    assert "rs#1" not in body.split("bootstrap never reached")[1].split("\n")[0], (
        "only the role that never got its bootstrap may be named")


def _dyn_crew(crew_root, monkeypatch, *, briefed: dict, joined: tuple, all_aboard_s=86400.0):
    """A DYNAMIC (R9) crew with a NONZERO all-aboard deadline, so the poll loop is entered.

    The pre-existing quorum regression runs at CREW_ALL_ABOARD_S=0, which skips the while-loop
    entirely — that is exactly why it could not see the undelivered-bootstrap branch.
    """
    import subprocess
    from crew import research_workspace as rw
    from crew.engine_r import EngineR
    monkeypatch.setattr(config, "RESEARCH_MAIN_DIR", crew_root / "Research_main")
    monkeypatch.setattr(config, "CREW_POLL_S", 0.0)
    monkeypatch.setattr(config, "CREW_ALL_ABOARD_S", all_aboard_s)
    order = ["RS#1", "RS#2", "RS#3", "SY"]
    plan = rw.prepare(CID, "a topic", {c: "claude" for c in order[:3]})
    st = CrewState(crew_id=CID, engine="R", preset="R9", goal="a topic", order=order,
                   members={c: CrewMember(role=c, pane_id=f"pane-{c}",
                                          briefed=briefed.get(c, True)) for c in order},
                   workspace=plan.path, created_at="2026-08-18T10:00:00+03:00")
    manifest.init_crew(st)
    binp = manifest.crew_dir(CID) / "bin"
    for c in joined:
        subprocess.run([str(binp / role_token(c)), "join"], check=True)
    eng = EngineR(st, is_ai={c: True for c in order})
    ticks = []
    eng.clock = lambda: len(ticks) * 1.0

    async def _sleep(_s):
        ticks.append(1)

    eng.sleep = _sleep
    return eng, ticks


def test_r9_degrades_to_quorum_when_a_researcher_bootstrap_never_landed(crew_root, monkeypatch):
    """THE R9 REGRESSION. The undelivered-bootstrap fail-fast was UNCONDITIONAL, so a dynamic
    crew with RS#1/RS#2/SY aboard and only RS#3 undelivered was BLOCKED at the first loop
    iteration — trampling the documented rule that a joined synthesizer plus
    RESEARCH_MIN_DONE_R2 joined researchers proceeds, dropping the never-joined researcher.

    "It can never join" is not "the crew is over": an undelivered researcher is exactly the
    never-joins case the quorum rule exists for, it just became knowable now instead of in 24h."""
    monkeypatch.setattr(config, "RESEARCH_MIN_DONE_R2", 2)
    eng, ticks = _dyn_crew(crew_root, monkeypatch,
                           briefed={"RS#3": False}, joined=("RS#1", "RS#2", "SY"))
    assert asyncio.run(eng._wait_aboard()) is True, "R9 must degrade, not block"
    assert len(ticks) <= 2, "and it must decide NOW, not sit out the all-aboard window"
    body = "\n".join(_log_body())
    assert "all-aboard quorum" in body and "rs#3" in body
    assert "bootstrap never reached" not in body
    assert [c for c, _s, _f in eng._researchers] == ["RS#1", "RS#2"], "RS#3 must be dropped"


def test_r9_still_waits_for_a_briefed_researcher_before_degrading(crew_root, monkeypatch):
    """A briefed-but-slow researcher may yet arrive — dropping it early throws away a
    perspective the crew was promised. Quorum is reachable, so keep waiting until it joins."""
    import subprocess
    monkeypatch.setattr(config, "RESEARCH_MIN_DONE_R2", 2)
    eng, ticks = _dyn_crew(crew_root, monkeypatch,
                           briefed={"RS#3": False}, joined=("RS#1", "SY"))
    binp = manifest.crew_dir(CID) / "bin"

    async def _sleep(_s):
        ticks.append(1)
        if len(ticks) == 3:                      # RS#2 was briefed, just slow
            subprocess.run([str(binp / role_token("RS#2")), "join"], check=True)

    eng.sleep = _sleep
    assert asyncio.run(eng._wait_aboard()) is True
    assert len(ticks) >= 3, "it must not drop a briefed researcher that had not yet joined"
    assert sorted(c for c, _s, _f in eng._researchers) == ["RS#1", "RS#2"]


def test_r9_stops_when_the_gate_can_no_longer_be_reached(crew_root, monkeypatch):
    """Two ways quorum becomes unreachable — both must stop, not wait out 24h."""
    monkeypatch.setattr(config, "RESEARCH_MIN_DONE_R2", 2)
    # (a) too few surviving researchers to ever make quorum
    eng, ticks = _dyn_crew(crew_root, monkeypatch,
                           briefed={"RS#2": False, "RS#3": False}, joined=("RS#1", "SY"))
    assert asyncio.run(eng._wait_aboard()) is False
    assert len(ticks) <= 2
    assert "bootstrap never reached" in "\n".join(_log_body())


def test_r9_stops_when_the_synthesizer_itself_never_got_its_bootstrap(crew_root, monkeypatch):
    """No synthesizer, no R9 to degrade to — however many researchers are aboard."""
    monkeypatch.setattr(config, "RESEARCH_MIN_DONE_R2", 2)
    eng, ticks = _dyn_crew(crew_root, monkeypatch,
                           briefed={"SY": False}, joined=("RS#1", "RS#2", "RS#3"))
    assert asyncio.run(eng._wait_aboard()) is False
    assert len(ticks) <= 2
    body = "\n".join(_log_body())
    assert "bootstrap never reached sy" in body
    assert "all-aboard quorum" not in body


def test_r8_stays_strict_when_a_bootstrap_never_landed(crew_root, monkeypatch):
    """A STATIC pair has no quorum to degrade to — both perspectives are the point."""
    eng, ticks = _dyn_crew(crew_root, monkeypatch,
                           briefed={"RS#3": False}, joined=("RS#1", "RS#2", "SY"))
    eng._dynamic = False
    assert asyncio.run(eng._wait_aboard()) is False
    assert "bootstrap never reached rs#3" in "\n".join(_log_body())


def test_engine_r_still_waits_for_a_briefed_role_that_has_not_joined_yet(crew_root, monkeypatch):
    """No false alarm: a role that DID get its bootstrap is simply still booting — keep waiting."""
    from crew import research_workspace as rw
    from crew.engine_r import EngineR
    monkeypatch.setattr(config, "RESEARCH_MAIN_DIR", crew_root / "Research_main")
    monkeypatch.setattr(config, "CREW_POLL_S", 0.0)
    monkeypatch.setattr(config, "CREW_ALL_ABOARD_S", 3.0)
    plan = rw.prepare(CID, "a topic", {"RS#1": "claude", "RS#2": "opencode"})
    st = CrewState(crew_id=CID, engine="R", preset="R8", goal="a topic",
                   order=["RS#1", "RS#2"],
                   members={"RS#1": CrewMember(role="RS#1", pane_id="pane-1", briefed=True),
                            "RS#2": CrewMember(role="RS#2", pane_id="pane-2", briefed=True)},
                   workspace=plan.path, created_at="2026-08-18T10:00:00+03:00")
    manifest.init_crew(st)
    import subprocess
    binp = manifest.crew_dir(CID) / "bin"
    subprocess.run([str(binp / role_token("RS#1")), "join"], check=True)

    eng = EngineR(st, is_ai={"RS#1": True, "RS#2": True})
    ticks = []
    eng.clock = lambda: len(ticks) * 1.0

    async def _sleep(_s):
        ticks.append(1)
        if len(ticks) == 2:      # RS#2 boots slowly, then joins
            subprocess.run([str(binp / role_token("RS#2")), "join"], check=True)

    eng.sleep = _sleep
    assert asyncio.run(eng._wait_aboard()) is True
    assert "bootstrap never reached" not in "\n".join(_log_body())
