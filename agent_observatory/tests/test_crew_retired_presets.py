"""S8 "Parallel Coders" and S9 "Audit Panel (vote)" are RETIRED — burned for good. S7 "Supervisor
Hub" was retired too, then RECLAIMED on a brand new engine ("C") for a fresh, fully LINEAR
pipeline — the opposite topology of the hub it replaces. The presets now run S1-S7.

S8/S9 were deleted rather than repaired, and their codes are BURNED (nothing is renumbered into
them). S7 is the one that came back: its box tree (`prompt_boxes/S7/`, `prompt_boxes_defaults/S7/`)
was KEPT through the retirement and is now REWIRED — unlike S8/S9's, which are gone outright and
stay gone. What this file locks is the shape of both halves of that history:

1. **The table ends at S7**, S1–S6 + the research pair came through the S7 retirement/rebirth
   untouched — code,
   label, engine, order, min_agents, topology, rework_target, dynamic_roles, and
   ``DEFAULT_PRESET``. A retirement (or a reclaim) that quietly re-labelled a survivor would be a
   rename, which is exactly what neither was.
2. **No orphan slots survive for S8/S9.** Both box trees (LIVE + the defaults mirror) lost
   ``S8/`` and ``S9/``, and no ``CO-1``/``CO-2``/``AU-1``/``AU-2``/``AU-3`` file is left anywhere
   in the tree. S7's tree, in contrast, is INTACT on both sides — reused, not orphaned, and now
   actually served again.
3. **History still opens.** Crews recorded under S8/S9 (still burned, permanently unknown codes)
   keep their ``crew.md`` saying so FOREVER — the record of what actually ran is not rewritten.
   So every seam that meets one of those codes has to treat it as *unknown* and DEGRADE (no preset
   chrome, no boxes), never raise: reading the crew, listing it, opening it, and re-briefing it on
   a resume all have to work with a code that is no longer in the table. (An OLD S7 crew — recorded
   under the retired hub, engine "B" — is a separate case: see
   test_an_old_engine_b_s7_crew_still_reads_back_as_history below. Its preset code now resolves to
   a DIFFERENT preset going forward; only the crew.md's own recorded fields are load-bearing for
   history, never a fresh ``presets.get`` lookup.)
4. **Engine B is gone from the table, not from the codebase.** No PRESETS entry reports engine
   "B" any more (research is "R"); ``EngineB`` itself survives untouched as the substrate R8/R9
   subclass (``crew/engine_r.py``).
"""
from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from observatory import config
from crew import manifest, presets, prompt_boxes as pb, roles
from crew.models import CrewState, CrewMember, DONE

#: Codes no longer selectable as a preset at all — permanently burned, unlike S7 (see below).
RETIRED = ("S8", "S9")
#: Both burned codes' box trees were actually DELETED (S7's was kept — see module docstring).
BOX_TREE_DELETED = ("S8", "S9")

#: The SURVIVORS, byte-for-byte: (label, engine, order, min_agents, topology, rework_target,
#: dynamic_roles). Hand-written on purpose — a table read back from presets.py could not catch
#: presets.py changing. Nothing here may move because S8/S9 left, or because S7 came back.
LOCKED = {
    "S1": ("Pair (coder↔auditor)", "A", ("CO", "AU"), 2, "linear", "CO", False),
    "S2": ("Research→Code→Audit", "A", ("RS", "CO", "AU"), 3, "linear", "CO", False),
    "S3": ("Plan→Code→Test", "A", ("PL", "CO", "TE"), 3, "linear", "CO", False),
    "S4": ("Code→Test→Audit→Supervise", "A", ("CO", "TE", "AU", "SU"), 4, "linear", "CO", False),
    "S5": ("Full Pipeline", "A", ("PL", "CO", "PO", "TE", "AU"), 5, "linear", "CO", False),
    "S6": ("Full SDLC + Docs + Integrate", "A",
           ("PL", "CO", "PO", "TE", "AU", "IN", "DO", "SU"), 8, "linear", "CO", False),
    "S7": ("Linear Pipeline", "C", ("CO", "TE", "AU", "SU"), 4, "linear", "CO", False),
    "R8": ("Research Pair", "R", ("RS", "RS"), 2, "research", "CO", False),
    "R9": ("Research Swarm", "R", ("RS", "RS", "SY"), 3, "research", "CO", True),
}

_CREW_PKG = Path(pb.__file__).resolve().parent
#: The slot names only S8/S9 ever had. None of these may survive as a file, anywhere.
ORPHAN_SLOTS = ("CO-1.txt", "CO-2.txt", "AU-1.txt", "AU-2.txt", "AU-3.txt")


# ------------------------------------------------------------------ A1: the table ends at S6
@pytest.mark.parametrize("code", RETIRED)
def test_a_retired_code_is_gone_from_the_table(code):
    assert code not in presets.PRESETS
    assert presets.get(code) is None
    assert presets.get(code.lower()) is None                # the lookup normalises; still gone
    assert presets.get(f"  {code}  ") is None
    assert presets.is_engine_a(code) is False               # …and never raises on the way


def test_the_presets_are_exactly_s1_to_s7_plus_r1_r2():
    assert list(presets.PRESETS) == ["S1", "S2", "S3", "S4", "S5", "S6", "S7", "R8", "R9"]
    assert presets.DEFAULT_PRESET == "S5"                   # the default did not move


@pytest.mark.parametrize("code,expected", sorted(LOCKED.items()))
def test_every_surviving_preset_is_unchanged(code, expected):
    """Nothing is renamed and nothing is renumbered: S1–S6 keep their codes and their fields."""
    p = presets.PRESETS[code]
    assert p.code == code
    assert (p.label, p.engine, p.order, p.min_agents,
            p.topology, p.rework_target, p.dynamic_roles) == expected


def test_the_duplicate_role_keying_survives_the_retirement_for_the_researchers():
    """S7/S8/S9 were the only presets that ever repeated a role — but not the only ones the
    keying scheme serves. R8 is ``(RS, RS)`` and R9 ``(RS, RS, SY)``, so the CO#1/CO#2-style
    keying they rode on is still load-bearing for engine R and must not be tidied away with
    them."""
    from crew.service import _disambiguate_order
    assert _disambiguate_order(presets.PRESETS["R8"].order) == ["RS#1", "RS#2"]
    assert _disambiguate_order(presets.PRESETS["R9"].order) == ["RS#1", "RS#2", "SY"]
    # …and no CREW preset needs it any more: S1-S6 are unique-role, so they pass through unchanged.
    for code, p in presets.PRESETS.items():
        if p.engine == "A":
            assert _disambiguate_order(p.order) == list(p.order), code
            assert len(set(p.order)) == len(p.order), code


def test_no_surviving_preset_claims_a_topology_the_engine_never_had():
    """"hub" left with S7, "parallel"/"voting" left with S8/S9 — no surviving preset claims any
    of them, and no PRESETS entry reports engine "B" any more (EngineB survives only as the
    research substrate, selectable via engine "R")."""
    assert {p.topology for p in presets.PRESETS.values()} == {"linear", "research"}
    assert [c for c, p in presets.PRESETS.items() if p.engine == "B"] == []


# ------------------------------------------------------- A2: no orphan box dirs or slot files
def test_the_live_and_defaults_trees_lost_s8_s9_but_kept_s7():
    for tree in (pb.boxes_dir(), pb.defaults_dir()):
        dirs = {d.name for d in tree.iterdir() if d.is_dir()}
        # S7's tree is deliberately KEPT and now RE-SERVED (the reborn linear engine reuses it).
        # R8/R9 are the research presets' boxes (RS + SY each).
        assert dirs == {"S1", "S2", "S3", "S4", "S5", "S6", "S7", "R8", "R9"}
        assert (tree / "S7").exists()
        for code in BOX_TREE_DELETED:
            assert not (tree / code).exists()
    assert set(pb.boxed_presets()) == {"S1", "S2", "S3", "S4", "S5", "S6", "S7", "R8", "R9"}


def test_the_defaults_mirror_holds_exactly_the_surviving_slots():
    """The mirror is the tree "Load defaults" fills from — an orphan seed there would still be
    served into a textarea, so it gets the same sweep the live tree gets."""
    for code in pb.boxed_presets():
        files = {p.name for p in (pb.defaults_dir() / code).iterdir()}
        assert files == {f"{slot}.txt" for slot in pb.slots(code)}, code


def test_not_one_orphan_slot_file_survives_anywhere():
    strays = [str(p) for p in _CREW_PKG.rglob("*.txt") if p.name in ORPHAN_SLOTS]
    assert strays == []


def test_the_orphan_slot_sweep_walks_the_whole_crew_package():
    """An rglob over a wrong root yields zero .txt files and reports zero orphans —
    the vacuous-green shape. The walked set must equal an independent recount of the
    same scope (os.walk — root-relative by construction), failing in BOTH directions."""
    from sweep_recount import assert_sweep_matches_recount, recount_tree_files

    assert _CREW_PKG.is_dir(), f"crew package missing — the orphan sweep is vacuous: {_CREW_PKG}"
    assert_sweep_matches_recount(
        sorted(_CREW_PKG.rglob("*.txt")),
        recount_tree_files([_CREW_PKG], suffixes=(".txt",)),
        what="the orphan-slot sweep")


# ------------------------------------------- A3: an unknown/retired code degrades, never raises
@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("OBSERVATORY_CREW_PROMPT_BOXES_DIR", str(tmp_path / "boxes"))
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    pb._warned.clear()
    import app as appmod
    return TestClient(appmod.app)


def test_the_box_catalog_skips_an_unknown_preset_instead_of_raising(client, monkeypatch):
    """The one raw ``PRESETS[code]`` in app.py. Feed the loop a code the table does not have —
    which is what a stale box dir on disk, or a hand-added override dir, hands it — and the panel
    must come back 200, one preset short, rather than take /crew and Settings down with a
    KeyError."""
    monkeypatch.setattr(pb, "boxed_presets", lambda: ("S1", "NOPE", "S99"))
    r = client.get("/api/crew/prompt_boxes")
    assert r.status_code == 200
    d = r.json()
    assert d["ok"] is True
    assert [p["code"] for p in d["presets"]] == ["S1"]      # the unknown ones are simply skipped
    assert [b["slot"] for b in d["presets"][0]["boxes"]] == ["CO", "AU"]


def test_the_presets_api_no_longer_offers_the_retired_ones(client):
    d = client.get("/api/crew/presets").json()
    codes = [p["code"] for p in d["presets"]]
    assert codes == ["S1", "S2", "S3", "S4", "S5", "S6", "S7", "R8", "R9"]
    assert not [c for c in codes if c in RETIRED]
    assert d["default"] == "S5"


def test_launching_a_retired_preset_is_refused_not_crashed(client):
    """The create path already guards (``presets.get``) — a bookmarked S8/S9 launch gets a
    clean 400. (S7 is no longer retired — see test_crew_box_wiring.py's
    test_s7_is_reclaimed_and_now_wired for what launching it does today.)"""
    for code in RETIRED:
        r = client.post("/api/crew", json={"preset": code, "goal": "x", "assignments": {}})
        assert r.status_code == 400
        assert f"unknown preset {code!r}" in r.json()["error"]


def test_forcing_engine_b_via_the_override_is_refused_not_silently_misrouted(client):
    """``engine`` is a raw override independent of the preset (``crew/cli.py``'s ``--engine``),
    so a bookmarked/scripted ``engine=B`` on any surviving preset (e.g. S1) could still reach
    ``CrewRunner.run()`` even after S7 itself is gone. Before the retirement that ran EngineB for
    real; now that ``run()`` has no "B" branch it would silently fall through to EngineA — quietly
    wrong rather than loudly refused. The create path must refuse it instead."""
    r = client.post("/api/crew",
                    json={"preset": "S1", "engine": "B", "goal": "x",
                          "assignments": {"CO": "%co", "AU": "%au"}})
    assert r.status_code == 400
    assert "engine B" in r.json()["error"]


# ---- the history: real crews ran under S7/S8/S9, and their crew.md says so forever -----------
def _retired_crew(tmp_path, code: str, crew_id: str = "2026-06-12_0001") -> CrewState:
    """A crew recorded EXACTLY as the store holds the real ones: retired preset code, engine B,
    duplicate role keys (``AU#1``…) for S8/S9, S7's own SU/CO/TE/AU order for S7. (Shape copied
    from crew_runs/2026-06-12_0001/crew.md.)"""
    if code == "S9":
        order = ["SU", "AU#1", "AU#2", "AU#3"]
    elif code == "S8":
        order = ["SU", "CO#1", "CO#2", "TE"]
    else:                                                    # S7 — its real, un-disambiguated order
        order = ["SU", "CO", "TE", "AU"]
    members = {c: CrewMember(role=c, pane_id=f"pane{i}", name="claude", runtime="claude",
                             joined=True) for i, c in enumerate(order)}
    st = CrewState(crew_id=crew_id, engine="B", preset=code, goal="audit the thing",
                   order=order, members=members, status=DONE,
                   workspace=str(tmp_path / "ws"), created_at="2026-06-12T13:17:48+03:00")
    manifest.crew_dir(crew_id).mkdir(parents=True, exist_ok=True)
    manifest.write_crew_md(st)
    return st


@pytest.mark.parametrize("code", RETIRED)
def test_a_crew_recorded_under_a_retired_preset_still_reads_back(client, tmp_path, code):
    _retired_crew(tmp_path, code)
    st = manifest.read_crew_md("2026-06-12_0001")
    assert st is not None
    assert st.preset == code                                # the record is NOT rewritten
    assert st.engine == "B" and st.status == DONE
    assert len(st.order) == 4


@pytest.mark.parametrize("code", RETIRED)
def test_a_retired_crew_still_lists_and_still_opens(client, tmp_path, code):
    """The two endpoints /crew renders a crew from — the ones the recorded runs go through."""
    _retired_crew(tmp_path, code)
    listed = client.get("/api/crew").json()["crews"]
    assert [c["preset"] for c in listed] == [code]

    r = client.get("/api/crew/2026-06-12_0001")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["state"]["preset"] == code
    assert body["state"]["status"] == DONE


@pytest.mark.parametrize("code", RETIRED)
def test_a_retired_crew_still_briefs_its_roles(client, tmp_path, code):
    """The hardest history seam: send_pair/resume RE-BRIEFS a reconstructed crew, so
    ``render_briefing`` meets the retired (burned) code long after the preset is gone. It must
    render the role's BUILT-IN duty (there is no box to serve any more) instead of raising."""
    st = _retired_crew(tmp_path, code)
    crew_dir = manifest.crew_dir(st.crew_id)
    lead = st.order[0]                                      # SU — engine B's lead
    txt = roles.render_briefing(lead, st, crew_dir)
    assert "**Your job:** " + roles.ROLE_DUTIES["SU"] in txt
    assert roles.operator_body(lead, st, crew_dir) == ""    # no boxes for a retired preset
    assert roles.plan_code(st) == ""                        # …and no planner contract either
    assert pb.read(code, "SU") is None


# ---- the history: an OLD S7 (hub) crew, recorded before the reclaim ---------------------------
def test_an_old_engine_b_s7_crew_still_reads_back_as_history(client, tmp_path):
    """S7 is different from S8/S9: its CODE was reclaimed, not burned — a NEW S7 crew today runs
    engine C's linear pipeline. But an OLD crew.md recorded before the reclaim, back when S7 meant
    the hub, still says ``engine: B, preset: S7`` — and that record is NOT rewritten (same rule as
    S8/S9's history). Reading, listing and opening it must keep working from the crew's OWN
    recorded fields, never from a fresh ``presets.get("S7")`` lookup (which now answers with a
    completely different topology). Unlike S8/S9, ``operator_body`` for this crew is NOT
    guaranteed empty any more — S7's box tree is genuinely wired today — so this test does not
    assert on it; the load-bearing guarantee is that history never raises."""
    st = _retired_crew(tmp_path, "S7")
    read_back = manifest.read_crew_md("2026-06-12_0001")
    assert read_back is not None
    assert read_back.preset == "S7" and read_back.engine == "B" and read_back.status == DONE
    assert read_back.order == ["SU", "CO", "TE", "AU"]      # the OLD hub order, not rewritten

    listed = client.get("/api/crew").json()["crews"]
    assert [c["preset"] for c in listed] == ["S7"]
    r = client.get("/api/crew/2026-06-12_0001")
    assert r.status_code == 200 and r.json()["ok"] is True

    crew_dir = manifest.crew_dir(st.crew_id)
    txt = roles.render_briefing("SU", st, crew_dir)          # must not raise
    assert "## Turn protocol" in txt or "## How to talk to the crew" in txt
