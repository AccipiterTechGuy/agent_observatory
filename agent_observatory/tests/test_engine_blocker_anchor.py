"""B5 — reserved-token blocker parser: dedup + the engine_b anchoring fix.

Every crew engine's ``_scan_blocker`` must halt the run ONLY on a real, agent-authored blocker —
an entry whose text STARTS WITH the reserved ``BLOCKER:`` token (exactly what ``bin/<role>
blocker`` emits) — and must NEVER halt on prose that merely MENTIONS the token mid-sentence (an
operator quoting the grammar, a coder describing a check). A substring match froze a live crew on
2026-07-05, and that last surviving substring copy lived in ``EngineB._scan_blocker`` — inherited,
via ``EngineR(EngineB)``, by every research crew.

B5 removes the duplication entirely: ``EngineA._scan_blocker`` (already anchored — this was pure
hygiene) and ``EngineB._scan_blocker`` (the fix — ``"BLOCKER:" in`` → anchored) now both delegate
to the ONE shared, anchored reader ``observatory.log_readers.scan_blocker`` (re-exported through
``crew.sensing``), the same reader the conveyor engine uses. Drift is now impossible.
"""
from __future__ import annotations

import subprocess

import pytest

from observatory import config
from observatory import log_readers
from crew import manifest
from crew.engine_a import EngineA
from crew.engine_b import EngineB
from crew.engine_c import EngineC
from crew.engine_r import EngineR
from crew.models import CrewMember, CrewState, role_token


@pytest.fixture
def crew_root(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    return tmp_path


def _crew(tmp, *, engine, order=("CO", "TE", "AU", "SU"), crew_id="2026-07-18_0001"):
    """A minimal crew whose real bin/<role> CLI exists (init_crew generates it)."""
    members = {c: CrewMember(role=c, pane_id=f"%{c}", runtime="claude") for c in order}
    st = CrewState(crew_id=crew_id, engine=engine, preset="S4",
                   goal="anchor the blocker parser", order=list(order), members=members,
                   workspace=str(tmp / "ws"), created_at="2026-07-18T00:02:00+03:00",
                   spawn_plan={c: {"runtime": "claude", "cwd": str(tmp / "ws")} for c in order})
    manifest.init_crew(st)
    return st


def test_engine_b_scan_blocker_ignores_prose_catches_real(crew_root):
    """THE FIX: EngineB (last substring copy) no longer false-halts on a prose mention, and still
    catches a real leading-token blocker. On the pre-B5 code the first assert failed (the run
    froze on the coder's harmless sentence)."""
    st = _crew(crew_root, engine="B")
    binp = manifest.crew_dir(st.crew_id) / "bin"
    eng = EngineB(st)

    subprocess.run([str(binp / role_token("CO")), "log",
                    "I avoided writing BLOCKER: literally anywhere in the diff"], check=True)
    assert eng._scan_blocker(-1) is None, "a mid-prose BLOCKER: mention must NEVER halt the run"

    subprocess.run([str(binp / role_token("CO")), "blocker",
                    "cannot proceed without sudo"], check=True)
    hit = eng._scan_blocker(-1)
    assert hit is not None and hit.startswith("BLOCKER:"), "a real leading-token blocker must halt"


def test_engine_a_scan_blocker_unchanged_and_anchored(crew_root):
    """The dedup for EngineA is behaviour-preserving: it was already anchored, and stays anchored."""
    st = _crew(crew_root, engine="A")
    binp = manifest.crew_dir(st.crew_id) / "bin"
    eng = EngineA(st)

    subprocess.run([str(binp / role_token("CO")), "log",
                    "checked there is no false BLOCKER: token mid-line"], check=True)
    assert eng._scan_blocker(-1) is None

    subprocess.run([str(binp / role_token("CO")), "blocker", "disk full"], check=True)
    assert (eng._scan_blocker(-1) or "").startswith("BLOCKER:")


def test_all_engines_agree_with_the_shared_reader(crew_root):
    """PARITY: on the same log, EngineA, EngineB and the shared log_readers.scan_blocker return the
    identical result — proof the three code paths are now ONE parser, not three that can drift."""
    st = _crew(crew_root, engine="B")
    binp = manifest.crew_dir(st.crew_id) / "bin"
    subprocess.run([str(binp / role_token("CO")), "log",
                    "no BLOCKER: here, just prose"], check=True)
    subprocess.run([str(binp / role_token("TE")), "blocker", "tests will not run"], check=True)

    log_path = manifest.log_path(st.crew_id)
    shared = log_readers.scan_blocker(log_path, -1)
    assert shared is not None and shared.startswith("BLOCKER:")
    assert EngineA(st)._scan_blocker(-1) == shared
    assert EngineB(st)._scan_blocker(-1) == shared


def test_subclasses_inherit_the_anchored_parser():
    """EngineR (research crews) inherits EngineB's now-fixed method; EngineC inherits EngineA's.
    Method identity encodes the plan's core concern: fixing engine_b fixes every research crew."""
    assert EngineR._scan_blocker is EngineB._scan_blocker
    assert EngineC._scan_blocker is EngineA._scan_blocker
