"""P0 — crew package foundation: manifest round-trip, the bash CLI emitting parseable
verdicts, path-containment, workspace prepare (plain), and the crew-import-guard."""
from __future__ import annotations

import ast
import subprocess
from pathlib import Path

import pytest

from observatory import config, normalize
from crew import manifest, workspace
from crew.models import CrewState, CrewMember, role_token


def _crew(tmp) -> CrewState:
    return CrewState(
        crew_id="2026-06-06_0001",
        engine="A",
        preset="S1",
        goal="add retry to the http client",
        order=["CO", "AU"],
        members={
            "CO": CrewMember(role="CO", pane_id="%18", name="claude"),
            "AU": CrewMember(role="AU", pane_id="%19", name="codex"),
        },
        workspace=str(tmp / "ws"),
        created_at="2026-06-06T12:00:00+03:00",
    )


@pytest.fixture
def crew_root(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    return tmp_path


def test_crew_md_roundtrip(crew_root):
    st = _crew(crew_root)
    manifest.init_crew(st)
    back = manifest.read_crew_md(st.crew_id)
    assert back is not None
    assert back.crew_id == st.crew_id
    assert back.preset == "S1"
    assert back.goal == st.goal
    assert back.workspace == st.workspace
    assert list(back.order) == ["CO", "AU"]
    assert set(back.members) == {"CO", "AU"}
    assert back.members["CO"].pane_id == "%18"
    # artifacts exist
    cd = manifest.crew_dir(st.crew_id)
    assert (cd / "log.md").is_file()
    assert (cd / "bin" / "crew").is_file()
    assert (cd / "bin" / "auditor").is_file()
    assert (cd / "briefing_coder.md").is_file()
    assert (cd / "crew_env.sh").is_file()


def test_cli_emits_parseable_verdict(crew_root):
    st = _crew(crew_root)
    manifest.init_crew(st)
    cd = manifest.crew_dir(st.crew_id)
    # the coder joins, the auditor files a PASS — both via the generated wrappers
    subprocess.run([str(cd / "bin" / "coder"), "join"], check=True)
    subprocess.run([str(cd / "bin" / "coder"), "log", "implemented retry"], check=True)
    subprocess.run([str(cd / "bin" / "auditor"), "verdict", "PASS", "looks good"], check=True)
    idx = normalize.index_log_md(
        manifest.log_path(st.crew_id), verdict_roles=frozenset({"auditor"})
    )
    assert idx["count"] >= 3
    roles = [e["role"] for e in idx["entries"]]
    assert "coder" in roles and "auditor" in roles
    assert idx["latest_verdict"] is not None
    assert idx["latest_verdict"]["kind"] == "PASS"
    # a coder echoing DECISION is NOT a verdict (auditor-only gate)
    subprocess.run([str(cd / "bin" / "coder"), "log", "DECISION: build approach chosen"], check=True)
    idx2 = normalize.index_log_md(
        manifest.log_path(st.crew_id), verdict_roles=frozenset({"auditor"})
    )
    assert idx2["latest_verdict"]["kind"] == "PASS"  # unchanged


def test_verdict_index_monotonic(crew_root):
    st = _crew(crew_root)
    manifest.init_crew(st)
    cd = manifest.crew_dir(st.crew_id)
    subprocess.run([str(cd / "bin" / "auditor"), "verdict", "NEEDS_FIX", "first"], check=True)
    subprocess.run([str(cd / "bin" / "coder"), "log", "fixed"], check=True)
    subprocess.run([str(cd / "bin" / "auditor"), "verdict", "PASS", "second"], check=True)
    idx = normalize.index_log_md(
        manifest.log_path(st.crew_id), verdict_roles=frozenset({"auditor"})
    )
    verdicts = idx["verdicts"]
    assert [v["kind"] for v in verdicts] == ["NEEDS_FIX", "PASS"]
    # position is derivable from the ordered entries list (crew's pointer basis)
    auditor_texts = [e["text"] for e in idx["entries"] if e["role"] == "auditor"]
    assert auditor_texts[0].startswith("DECISION: NEEDS_FIX")
    assert auditor_texts[-1].startswith("DECISION: PASS")


def test_path_containment(crew_root):
    with pytest.raises(ValueError):
        manifest.crew_dir("../evil")
    with pytest.raises(ValueError):
        manifest.crew_dir("a/b")


def test_workspace_prepare_plain(crew_root):
    st = _crew(crew_root)
    manifest.init_crew(st)
    plan = workspace.prepare(st.crew_id, target_repo="/nonexistent/not/a/repo", mode="plain")
    assert plan.is_worktree is False
    assert Path(plan.path).is_dir()


def test_role_token():
    assert role_token("CO") == "coder"
    assert role_token("AU") == "auditor"
    assert role_token("CO#1") == "co#1"


_CREW_PKG = Path(__file__).resolve().parents[1] / "crew"


def _crew_py_files():
    """Every .py under crew/ — the import guard's real list, so the recount guard
    grades the list the guard actually walks."""
    return sorted(_CREW_PKG.rglob("*.py"))


def test_crew_import_guard():
    """crew/ must NEVER import ptyd_client (it drives agents ONLY through observatory.actions).
    This makes the 'zero new privileged surface' invariant enforced, not just voluntary."""
    offenders = []
    for py in _crew_py_files():
        tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                if node.module.endswith("ptyd_client"):
                    offenders.append(f"{py.name}: from {node.module}")
                if node.module.endswith("observatory.ptyd_client"):
                    offenders.append(f"{py.name}: {node.module}")
            if isinstance(node, ast.Import):
                for a in node.names:
                    if a.name.endswith("ptyd_client"):
                        offenders.append(f"{py.name}: import {a.name}")
    assert not offenders, f"crew/ must not import ptyd_client: {offenders}"


def test_the_import_guard_walks_the_whole_crew_package():
    """The guard above passed with no scope check of its own: an rglob over a wrong or
    missing root yields zero files and reports 'no offenders'. The scanned set must
    equal an independent recount (os.walk — root-relative by construction), failing in
    BOTH directions."""
    from sweep_recount import assert_sweep_matches_recount, recount_tree_files

    assert _CREW_PKG.is_dir(), f"crew package missing — the import guard is vacuous: {_CREW_PKG}"
    assert_sweep_matches_recount(
        _crew_py_files(),
        recount_tree_files([_CREW_PKG], suffixes=(".py",)),
        what="the crew import guard")
