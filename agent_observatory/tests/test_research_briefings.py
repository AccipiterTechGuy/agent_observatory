"""Research briefings (R1/R2) — variant + field coverage (R1 spec §14 step 3)."""
from __future__ import annotations

from common.role_cli import role_command

from crew import roles
from crew.models import CrewState, CrewMember


def _crew(preset, order, runtimes, ws="/tmp/Research_main/topic_research_2026-06-10_154212"):
    members = {c: CrewMember(role=c, pane_id=f"%{i}", runtime=runtimes[i])
               for i, c in enumerate(order)}
    return CrewState(crew_id="2026-06-10_0042", engine="R", preset=preset,
                     goal="Compare WebSocket reconnect strategies\nDetails: focus on backoff.",
                     order=list(order), members=members, workspace=ws)


CD = "/tmp/crew_runs/2026-06-10_0042"


def test_r1_agent2_doubles_as_synthesizer():
    """The pair's LAST researcher (②) writes the synthesis (moved from ① on 2026-11-24)."""
    crew = _crew("R1", ["RS#1", "RS#2"], ["claude", "codex"])
    b = roles.render_briefing("RS#2", crew, CD, runtime="codex")
    assert "Researcher ② (+ synthesizer)" in b
    assert f"{crew.workspace}/2_codex/" in b and "research.md" in b
    assert "your row is slot 2" in b
    assert "## Phase 2 — synthesis" in b and "synthesis/synthesis.md" in b
    assert f"{crew.workspace}/1_claude/research.md" in b     # phase-2 reads BOTH files
    assert "row `S`" in b
    assert f"{crew.workspace}/1_claude/" in b                # independence rule names ①'s dir
    assert f"{role_command(CD, 'rs#2')} join" in b


def test_r1_agent1_research_only():
    crew = _crew("R1", ["RS#1", "RS#2"], ["claude", "codex"])
    b = roles.render_briefing("RS#1", crew, CD, runtime="claude")
    assert "Researcher ①" in b and "(+ synthesizer)" not in b
    assert "## Phase 2" not in b
    assert "your row is slot 1" in b and "1_claude" in b
    assert f"{crew.workspace}/2_codex/" in b                 # told not to read ②'s dir


def test_r2_dedicated_synthesizer_waits():
    crew = _crew("R2", ["RS#1", "RS#2", "RS#3", "SY"],
                 ["claude", "codex", "opencode", "claude"])
    b = roles.render_briefing("SY", crew, CD, runtime="claude")
    assert "you are the Synthesizer (S)" in b
    assert "## Phase 1 — WAIT" in b and "do NOTHING" in b
    assert "## Phase 2 — synthesis" in b
    for f in ("1_claude", "2_codex", "3_opencode"):
        assert f"{crew.workspace}/{f}/research.md" in b      # reads ALL researcher files
    assert "your row is slot S" in b
    # researchers in R2 do NOT get the synthesis phase
    r3 = roles.render_briefing("RS#3", crew, CD, runtime="opencode")
    assert "## Phase 2" not in r3 and "your row is slot 3" in r3 and "3_opencode" in r3
    # R2 researcher ① does NOT double (the SY exists)
    r1 = roles.render_briefing("RS#1", crew, CD, runtime="claude")
    assert "(+ synthesizer)" not in r1


def test_operator_custom_briefing_appended():
    crew = _crew("R1", ["RS#1", "RS#2"], ["claude", "codex"])
    crew.members["RS#2"].briefing = "Prefer primary sources over blogs."
    b = roles.render_briefing("RS#2", crew, CD, runtime="codex")
    assert "## Operator notes" in b and "primary sources" in b


def test_non_research_presets_untouched():
    crew = _crew("S1", ["CO", "AU"], ["claude", "codex"])
    b = roles.render_briefing("CO", crew, CD, runtime="claude")
    assert "Crew roster" in b and "## Phase 1" not in b      # the standard brief, unchanged
