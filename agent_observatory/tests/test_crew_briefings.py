"""Per-role custom briefings: render_briefing merges custom md + contract clauses;
the file picker is path-contained."""
from __future__ import annotations

import pytest

from common.role_cli import role_command

from observatory import config
from crew import manifest, roles
from crew.models import CrewState, CrewMember, role_token
from crew.service import CrewRegistry


@pytest.fixture
def crew_root(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    monkeypatch.setattr(config, "CREW_BRIEFINGS_DIR", tmp_path / "briefs")
    (tmp_path / "briefs").mkdir()
    # These crews are S1, a preset whose prompt BOXES are now served (roles.WIRED_BOX_PRESETS)
    # and ship SEEDED. This file is about the OTHER body source — the per-crew custom briefing —
    # and about what a role gets with no body at all, so point the box tree at an empty dir:
    # no box => the built-in duty line, which is exactly what these tests assert. The box path
    # itself is covered in test_crew_box_wiring.py (against the real, seeded tree).
    monkeypatch.setenv("OBSERVATORY_CREW_PROMPT_BOXES_DIR", str(tmp_path / "no_boxes"))
    return tmp_path


def _state(tmp, co_brief="") -> CrewState:
    return CrewState(
        crew_id="2026-06-06_0001", engine="A", preset="S1", goal="demo",
        order=["CO", "AU"],
        members={
            "CO": CrewMember(role="CO", pane_id="%1", name="claude", briefing=co_brief),
            "AU": CrewMember(role="AU", pane_id="%2", name="claude"),
        },
        workspace=str(tmp / "ws"), created_at="2026-06-06T12:00:00+03:00")


def test_default_briefing(crew_root):
    st = _state(crew_root)
    manifest.init_crew(st)
    txt = (manifest.crew_dir(st.crew_id) / "briefing_coder.md").read_text(encoding="utf-8")
    assert "**Your job:**" in txt
    assert role_command("", "coder") in txt and "join" in txt   # contract clauses always present


def test_custom_paste_briefing(crew_root):
    custom = "## Custom coder brief\nUse asyncio, write hello.py, NO external deps."
    st = _state(crew_root, co_brief=custom)
    manifest.init_crew(st)
    txt = (manifest.crew_dir(st.crew_id) / "briefing_coder.md").read_text(encoding="utf-8")
    assert "Custom coder brief" in txt                 # operator md present
    assert "Use asyncio" in txt
    assert "**Your job:**" not in txt                  # default duty replaced
    # contract clauses STILL present so the engine keeps working
    assert role_command("", "coder") in txt and "verdict" in txt and st.workspace in txt
    # the AU (no custom) still gets its default duty
    au = (manifest.crew_dir(st.crew_id) / "briefing_auditor.md").read_text(encoding="utf-8")
    assert "**Your job:**" in au


def test_gate_completeness_clause(crew_root):
    """Gate roles (AU) get the 'a PASS ENDS the crew' completeness contract; non-gate
    roles (CO) do not. Guards against a scoped/partial PASS silently ending the crew."""
    st = _state(crew_root)
    manifest.init_crew(st)
    cd = manifest.crew_dir(st.crew_id)
    au = (cd / "briefing_auditor.md").read_text(encoding="utf-8")
    co = (cd / "briefing_coder.md").read_text(encoding="utf-8")
    assert "a PASS ENDS the crew" in au
    assert "scoped PASS" in au and "NEEDS_FIX" in au
    assert "a PASS ENDS the crew" not in co   # coder is not a gate role


def test_gate_clause_survives_custom_brief(crew_root):
    """An operator custom brief replaces the duty line but must NOT strip the completeness
    contract — that's the exact failure mode (a custom-briefed auditor PASSing a partial)."""
    au_custom = "## Custom auditor brief\nFocus on the storage redesign parity gates."
    st = _state(crew_root)
    st.members["AU"].briefing = au_custom
    manifest.init_crew(st)
    au = (manifest.crew_dir(st.crew_id) / "briefing_auditor.md").read_text(encoding="utf-8")
    assert "Custom auditor brief" in au          # operator md present
    assert "**Your job:**" not in au             # default duty replaced
    assert "a PASS ENDS the crew" in au          # ...but the contract STILL there


def test_briefing_file_resolution_contained(crew_root):
    reg = CrewRegistry()
    f = config.CREW_BRIEFINGS_DIR / "my_coder.md"
    f.write_text("# from file\nbuild it well", encoding="utf-8")
    # by name
    assert "from file" in reg._read_briefing_file("my_coder.md")
    # by absolute path under root
    assert "from file" in reg._read_briefing_file(str(f))
    # escape attempt refused
    assert reg._read_briefing_file("../secret.md") == ""
    assert reg._read_briefing_file("/etc/passwd") == ""
    # listing
    names = [x["name"] for x in reg.briefing_files()]
    assert "my_coder.md" in names


def test_resolve_briefing_modes(crew_root):
    reg = CrewRegistry()
    assert reg._resolve_briefing(None) == ""
    assert reg._resolve_briefing({"mode": "default"}) == ""
    assert reg._resolve_briefing({"mode": "paste", "text": "hi"}) == "hi"
    (config.CREW_BRIEFINGS_DIR / "x.md").write_text("filebody", encoding="utf-8")
    assert reg._resolve_briefing({"mode": "file", "file": "x.md"}) == "filebody"
