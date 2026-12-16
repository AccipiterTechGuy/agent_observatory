"""Research-crew prompt boxes (R8/R9) — what the research brief SERVES.

R8/R9 render a dedicated research brief (``roles._render_research_briefing``). Their boxes
(``prompt_boxes.RESEARCH_SLOTS``) feed only its instruction part:

* R9: ``RS`` — every researcher's brief, placed before Phase 1; ``SY`` — the synthesis brief,
  for the dedicated synthesizer and nobody else.
* R8 (the pair): ``RS-1`` / ``RS-2`` — one box per agent. The LAST researcher (②) writes the
  synthesis, following the PHASE 2 — SYNTHESIS section at the end of its own box.

The engine-owned half (output folder, the independence rule, the STATUS.txt row flips, the crew
commands) is rendered around the box and survives any body. An EMPTY box renders the brief exactly
as before the boxes existed. Every test points the loader at a throwaway tree, except the last,
which reads the shipped one.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from common.role_cli import role_command

from crew import prompt_boxes as pb
from crew import roles
from crew.models import CrewMember, CrewState

CD = "/tmp/crew_runs/2026-06-10_0042"
WS = "/tmp/Research_main/topic_research_2026-06-10_154212"


def _crew(preset, order, runtimes, notes=None):
    members = {c: CrewMember(role=c, pane_id=f"%{i}", runtime=runtimes[i],
                             briefing=(notes or {}).get(c, ""))
               for i, c in enumerate(order)}
    return CrewState(crew_id="2026-06-10_0042", engine="R", preset=preset,
                     goal="Compare WebSocket reconnect strategies", order=list(order),
                     members=members, workspace=WS)


def _r8(notes=None):
    return _crew("R8", ["RS#1", "RS#2"], ["claude", "codex"], notes)


def _r9(preset="R9", notes=None):
    return _crew(preset, ["RS#1", "RS#2", "RS#3", "SY"], ["claude", "codex", "opencode", "claude"],
                 notes)


def _brief(code, crew):
    return roles.render_briefing(code, crew, CD, "claude")


@pytest.fixture
def boxes(tmp_path, monkeypatch):
    """A throwaway box tree — the shipped boxes are never written by a test."""
    root = tmp_path / "boxes"
    monkeypatch.setenv("OBSERVATORY_CREW_PROMPT_BOXES_DIR", str(root))
    pb._warned.clear()
    return root


def _save(preset, slot, body):
    assert pb.write(preset, slot, body) == body.strip()


# ------------------------------------------------------------------------- empty box = built-in
#: Briefs rendered with no box saved. R9's are the code as it stood BEFORE the research boxes
#: existed (origin/main at 840ed5c); R8's were re-recorded when the pair moved the synthesis
#: from agent ① to agent ② (2026-11-24). An empty box must reproduce them byte-for-byte.
_GOLDEN = Path(__file__).resolve().parent / "data" / "research_briefs_golden"


@pytest.mark.parametrize("preset,crew_fn,codes", [
    ("R8", _r8, ["RS#1", "RS#2"]),
    ("R9", _r9, ["RS#1", "RS#2", "RS#3", "SY"]),
])
def test_an_empty_box_renders_the_brief_byte_for_byte_as_before(boxes, preset, crew_fn, codes,
                                                                 monkeypatch):
    # The golden briefs are the Linux/macOS text (`<run>/bin/<role>`). On Windows the briefing
    # names `<run>\bin\<role>.cmd` and adds a long-text section — by design, and covered by
    # tests/test_role_cli_windows.py — so pin the OS this byte-for-byte comparison is about.
    import observatory.platform
    monkeypatch.setattr(observatory.platform, "current_os", lambda: "linux")
    crew = crew_fn()
    for code in codes:
        want = (_GOLDEN / f"{preset}_{code.replace('#', '-')}.md").read_text(encoding="utf-8")
        assert _brief(code, crew) == want, f"{preset}/{code}"
    first = codes[0]
    noted = crew_fn(notes={first: "use primary sources"})
    want = (_GOLDEN / f"{preset}_{first.replace('#', '-')}_notes.md").read_text(encoding="utf-8")
    assert _brief(first, noted) == want, f"{preset}/{first} with operator notes"


def test_an_empty_tree_serves_the_built_in_research_lines(boxes):
    b = _brief("RS#2", _r8())
    assert f"- {roles.RESEARCH_DEFAULTS['RS']}" in b
    assert "Your research brief" not in b
    s = _brief("SY", _r9())
    assert "Write the merged, deduplicated synthesis to" in s and "DISAGREE" in s
    assert "Your synthesis brief" not in s


# ------------------------------------------------------------------------------- the RS box
@pytest.mark.parametrize("crew_fn,codes", [(_r9, ["RS#1", "RS#2", "RS#3"])])
def test_the_rs_box_reaches_every_researcher_and_the_protocol_stays(boxes, crew_fn, codes):
    preset = crew_fn().preset
    _save(preset, "RS", "CITE PRIMARY SOURCES ONLY")
    crew = crew_fn()
    for code in codes:
        b = _brief(code, crew)
        assert "## Your research brief (operator-provided — follow it)" in b
        assert "CITE PRIMARY SOURCES ONLY" in b
        assert b.index("CITE PRIMARY SOURCES ONLY") < b.index("## Phase 1 — research (now)")
        assert "- Research the topic following your research brief above." in b
        assert roles.RESEARCH_DEFAULTS["RS"] not in b
        # the engine-owned half is still there, after the box
        assert "/research.md" in b and "INDEPENDENCE RULE" in b
        assert "PENDING` -> last word DONE" in b
        assert f"{role_command(CD, code.lower())} join" in b


def test_the_rs_box_is_not_served_to_the_synthesizer(boxes):
    _save("R9", "RS", "RESEARCHER ONLY TEXT")
    assert "RESEARCHER ONLY TEXT" not in _brief("SY", _r9())


# ------------------------------------------------------------------------------- the SY box
def test_the_sy_box_reaches_r9s_synthesizer_only(boxes):
    _save("R9", "SY", "MERGE BY THEME")
    crew = _r9()
    s = _brief("SY", crew)
    assert "### Your synthesis brief (operator-provided — follow it)" in s
    assert "MERGE BY THEME" in s
    assert f"- Write the synthesis to {WS}/synthesis/synthesis.md, following your" in s
    assert "row `S` change the last word PENDING -> DONE" in s          # the protocol stays...
    # ...and comes AFTER the box, as the crew presets' protocol follows their body
    assert s.index("MERGE BY THEME") < s.index("- Write the synthesis to")
    assert s.index("MERGE BY THEME") < s.index("row `S` change the last word")
    for code in ("RS#1", "RS#2", "RS#3"):                               # R9 researchers: no synthesis
        assert "MERGE BY THEME" not in _brief(code, crew)


def test_r8_each_agent_gets_its_own_box_and_agent_two_synthesizes(boxes):
    _save("R8", "RS-1", "ONE: RESEARCH ONLY")
    _save("R8", "RS-2", "TWO: RESEARCH\n\n## PHASE 2 — SYNTHESIS\nMERGE BY THEME")
    crew = _r8()
    one, two = _brief("RS#1", crew), _brief("RS#2", crew)
    assert "ONE: RESEARCH ONLY" in one and "TWO: RESEARCH" not in one
    assert "TWO: RESEARCH" in two and "ONE: RESEARCH ONLY" not in two
    # ① researches only — no Phase 2, no synthesis title
    assert "Researcher ① (rs#1)" in one and "## Phase 2" not in one and "MERGE BY THEME" not in one
    # ② researches, then synthesizes from the section at the end of its own box
    assert "Researcher ② (+ synthesizer)" in two
    assert two.index("MERGE BY THEME") < two.index("## Phase 1 — research (now)")
    assert two.index("## Phase 1") < two.index("## Phase 2 — synthesis")
    assert "PHASE 2 — SYNTHESIS section of your research brief above." in two
    assert "row `S` change the last word PENDING -> DONE" in two
    assert "Your synthesis brief" not in two
    # an SY box is not an R8 slot — nothing can serve one
    assert pb.read("R8", "SY") is None


# --------------------------------------------------------------------------- shared behaviour
def test_cmd_expands_to_the_roles_own_command(boxes):
    _save("R9", "RS", "when stuck run: <cmd> log 'stuck'")
    b = _brief("RS#2", _r9())
    assert f"when stuck run: {role_command(CD, 'rs#2')} log 'stuck'" in b
    assert "<cmd>" not in b


def test_one_off_notes_are_still_appended_after_the_box(boxes):
    _save("R8", "RS-2", "SAVED STANDARD")
    b = _brief("RS#2", _r8(notes={"RS#2": "focus on mobile clients"}))
    assert "SAVED STANDARD" in b and "## Operator notes (follow these too)" in b
    assert b.index("SAVED STANDARD") < b.index("focus on mobile clients")


def test_an_unwired_preset_serves_no_box(boxes, monkeypatch):
    _save("R9", "RS", "NOT YET")
    monkeypatch.setattr(roles, "WIRED_BOX_PRESETS", ("S1",))
    b = _brief("RS#1", _r9())
    assert "NOT YET" not in b and f"- {roles.RESEARCH_DEFAULTS['RS']}" in b


def test_a_crew_recorded_under_a_legacy_code_gets_the_canonical_boxes(boxes):
    """R2 is an alias of R9 (presets.ALIASES): an old crew.md is served R9's boxes."""
    _save("R9", "SY", "LEGACY CREW, CURRENT BOX")
    assert "LEGACY CREW, CURRENT BOX" in _brief("SY", _r9(preset="R2"))


def test_a_broken_box_degrades_to_the_built_in_line(boxes):
    (boxes / "R8").mkdir(parents=True)
    (boxes / "R8" / "RS-2.txt").write_bytes(b"\xff\xfe not utf-8 \x80")
    b = _brief("RS#2", _r8())
    assert f"- {roles.RESEARCH_DEFAULTS['RS']}" in b


# ------------------------------------------------------------------------ the shipped tree
def test_the_shipped_boxes_are_served_and_seeded_alike(monkeypatch):
    """The shipped R8/R9 boxes reach the brief, and the "Load defaults" mirror holds the same text."""
    monkeypatch.delenv("OBSERVATORY_CREW_PROMPT_BOXES_DIR", raising=False)
    monkeypatch.delenv("OBSERVATORY_CREW_PROMPT_BOXES_DEFAULTS_DIR", raising=False)
    for preset in ("R8", "R9"):
        for slot in pb.slots(preset):
            body = pb.read(preset, slot)
            assert body and body.startswith("You are the ")
            assert pb.read_default(preset, slot) == body
    assert "You are the INDEPENDENT RESEARCHER" in _brief("RS#2", _r9())
    assert "You are the SYNTHESIZER." in _brief("SY", _r9())
    one, two = _brief("RS#1", _r8()), _brief("RS#2", _r8())
    assert "You are the INDEPENDENT RESEARCHER" in one and "PHASE 2 — SYNTHESIS" not in one
    assert "You are the INDEPENDENT RESEARCHER" in two and "PHASE 2 — SYNTHESIS" in two
