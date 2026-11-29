"""``research_mode`` (auto | repo | fresh) — which of the researcher's TWO prompt boxes a crew
gets served (card 2/12's locked addition).

The researcher is the one role with two boxes (``RS-repo.txt`` / ``RS-fresh.txt``, card 1). WHICH
one a crew is served is DATA, not code: the /crew create form offers the choice for any preset
that has an RS, and the crew carries it on its record from then on. Locked here:

* the model: default "auto", every valid value round-trips through crew.md, junk/legacy reads
  back as the default (an old crew must still load);
* ``create()``: records the mode, refuses an unknown one (never a silent downgrade to auto);
* ``POST /api/crew`` hands the field through, and the /crew form shows the selector ONLY for a
  preset that has a researcher.

The engine does not read the field yet — that is a later wiring card.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from observatory import config
from crew import manifest, presets as presets_mod
from crew.models import (CrewState, CrewMember, DEFAULT_RESEARCH_MODE, RESEARCH_MODES,
                         clean_research_mode)
from crew.service import CrewRegistry

_ROOT = Path(__file__).resolve().parent.parent
_CREW_JS = (_ROOT / "static" / "crew.js").read_text(encoding="utf-8")
_CREW_HTML = (_ROOT / "templates" / "crew.html").read_text(encoding="utf-8")


@pytest.fixture
def crew_root(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    # The spawn cwd too: create(target_repo=None) falls back to it, and it lives INSIDE this repo,
    # so workspace.prepare() would find the checkout the tests run in and graft a real crew worktree
    # + branch onto it (gitignored, so it accumulates silently). tmp_path is in no git repo.
    spawn_cwd = tmp_path / "spawn_cwd"
    spawn_cwd.mkdir()
    monkeypatch.setattr(config, "AGENT_SPAWN_CWD", str(spawn_cwd))
    return tmp_path


def _state(tmp_path, mode=None):
    kw = {} if mode is None else {"research_mode": mode}
    return CrewState(
        crew_id="2026-07-13_0001", engine="A", preset="S2",
        goal="research then build", order=["RS", "CO", "AU"],
        members={c: CrewMember(role=c, pane_id=f"%{i}", name="claude")
                 for i, c in enumerate(["RS", "CO", "AU"])},
        workspace=str(tmp_path / "ws"), created_at="2026-07-13T12:00:00+03:00", **kw)


# ------------------------------------------------------------------------------------- the value
def test_clean_research_mode_folds_blanks_and_refuses_junk():
    assert RESEARCH_MODES == ("auto", "repo", "fresh")
    for value in (None, "", "   "):
        assert clean_research_mode(value) == DEFAULT_RESEARCH_MODE == "auto"
    assert clean_research_mode("  RePo ") == "repo"          # case/space tolerant
    assert clean_research_mode("fresh") == "fresh"
    # a wrong value is a caller ERROR, not an implicit auto — the caller must refuse it
    assert clean_research_mode("online") is None
    assert clean_research_mode("git") is None


# ------------------------------------------------------------------------------------- the model
def test_default_is_auto_and_rides_the_crew_record(crew_root, tmp_path):
    st = _state(tmp_path)
    assert st.research_mode == "auto"
    assert st.to_dict()["research_mode"] == "auto"          # what /api/crew serves


@pytest.mark.parametrize("mode", ["auto", "repo", "fresh"])
def test_every_mode_roundtrips_through_crew_md(crew_root, tmp_path, mode):
    st = _state(tmp_path, mode)
    manifest.init_crew(st)
    back = manifest.read_crew_md(st.crew_id)
    assert back is not None and back.research_mode == mode


def test_a_crew_md_without_the_field_reads_back_as_auto(crew_root, tmp_path):
    """Back-compat: every crew written before this field existed must still load."""
    fm = _state(tmp_path).to_frontmatter()
    fm.pop("research_mode")
    assert CrewState.from_frontmatter(fm).research_mode == "auto"
    fm["research_mode"] = "nonsense"                          # ...and junk degrades, never raises
    assert CrewState.from_frontmatter(fm).research_mode == "auto"


# ------------------------------------------------------------------------------------- create()
def _create(monkeypatch, crew_root, **kw):
    """create() far enough to build the record: no panes, no spawns, plain workspace."""
    reg = CrewRegistry()
    monkeypatch.setattr(reg, "_agent_kind_for", lambda pid: "claude")
    body = {"preset": "S2", "goal": "map the repo then build",
            "assignments": {"RS": "%1", "CO": "%2", "AU": "%3"}}
    body.update(kw)
    return reg, reg.create(**body)


def test_create_records_the_requested_mode(monkeypatch, crew_root):
    _reg, res = _create(monkeypatch, crew_root, research_mode="fresh")
    assert res["ok"] is True
    st = manifest.read_crew_md(res["crew_id"])
    assert st.research_mode == "fresh"


def test_create_defaults_to_auto_when_the_caller_says_nothing(monkeypatch, crew_root):
    """The CLI/skill never sends the field — those crews must still get a real mode."""
    _reg, res = _create(monkeypatch, crew_root)
    assert res["ok"] is True
    assert manifest.read_crew_md(res["crew_id"]).research_mode == "auto"


def test_create_refuses_an_unknown_mode(monkeypatch, crew_root):
    _reg, res = _create(monkeypatch, crew_root, research_mode="deep-web")
    assert res["ok"] is False
    assert "research_mode" in res["error"] and "auto|repo|fresh" in res["error"]


# ------------------------------------------------------------------------------------- the form
def test_the_api_hands_research_mode_to_create():
    # The POST /api/crew handler moved out of app.py into api/crew.py (A5 architecture
    # refactor); this reads the module that OWNS the route now, so the assertion keeps
    # testing the real call site instead of silently passing over a file it left.
    import api.crew as crewmod
    src = Path(crewmod.__file__).read_text(encoding="utf-8")
    assert 'research_mode=body.get("research_mode")' in src


def test_the_selector_is_offered_only_for_a_preset_with_a_researcher():
    # the field exists on the form, hidden until a researcher preset is picked
    assert 'id="row-research-mode"' in _CREW_HTML and 'id="research-mode"' in _CREW_HTML
    for mode in RESEARCH_MODES:
        assert f'<option value="{mode}"' in _CREW_HTML
    assert 'function hasResearcher(p) { return ((p && p.order) || []).indexOf("RS") >= 0; }' in _CREW_JS
    assert 'rowMode.style.display = hasResearcher(p) ? "" : "none"' in _CREW_JS
    # ...and the choice rides the create POST for exactly those presets
    assert "if (mode && hasResearcher(p)) body.research_mode = mode.value;" in _CREW_JS


def test_every_preset_that_has_RS_gets_the_selector():
    """The rule is 'the preset's order contains RS' — S2 (boxed) and the research presets."""
    with_rs = [c for c, p in presets_mod.PRESETS.items() if "RS" in p.order]
    assert set(with_rs) == {"S2", "R8", "R9"}   # research codes renumbered 2026-07-28


def test_research_codes_are_r8_r9_and_the_old_ones_still_resolve():
    """R1/R2 were renumbered to R8/R9 so every preset owns a UNIQUE NUMBER across both families.

    "S2" (Research→Code→Audit, a coder pipeline) and "R2" (Research Swarm) are one keystroke and
    one glance apart, and picking the wrong one launches a completely different crew — that
    mis-launch happened. With S1-S7 + R8/R9 the digit alone is unambiguous.

    The old codes must keep RESOLVING forever: crews already on disk carry `preset: "R2"` in their
    crew.md (one was mid-run when this landed) and /crew + /closed render from that field.
    """
    from crew import presets as P
    assert P.get("R8").label == "Research Pair"
    assert P.get("R9").label == "Research Swarm"
    assert P.get("R1").code == "R8" and P.get("R2").code == "R9"      # aliases resolve
    assert P.canonical("R2") == "R9" and P.canonical("S2") == "S2"
    assert "R1" not in P.PRESETS and "R2" not in P.PRESETS            # not LISTED — the UI teaches R8/R9
    codes = list(P.PRESETS)
    digits = [c[1:] for c in codes]
    assert len(set(digits)) == len(digits), f"a digit is reused across families: {codes}"
