"""S2's prompt boxes are SERVED into the role briefings (build order 5/12).

S2 (Research→Code→Audit) reuses S1's seam — ``crew/roles.py::operator_body`` — so the contract
it inherits is only re-pinned here for S2's own roles (body before the protocol block; no box =>
today's briefing byte-for-byte; a bad box degrades ONE briefing, never a crew).

What is NEW on this card, and is what this file is really about, is the RESEARCHER's TWO boxes
(``crew/roles.py::box_slot``): S2 is the first wired preset with an RS, and RS has two flavours.
Which one a crew is served is DATA — the crew's ``research_mode``:

    repo  -> RS-repo · fresh -> RS-fresh · auto (the default, and what a missing/junk field folds
    to) -> RS-repo when the crew HAS a repo (repo_root), RS-fresh when it is a sandbox.

The chosen box is the ONLY one read: an empty RS-fresh serves the BUILT-IN researcher briefing —
never the RS-repo text the operator wrote for the other situation.
"""
from __future__ import annotations

import logging

import pytest

from common.role_cli import role_command

from observatory import config
from crew import manifest, prompt_boxes, roles
from crew.models import CrewState, CrewMember


ORDER = ("RS", "CO", "AU")
CD = "/tmp/crew_runs/2026-07-13_0002"


@pytest.fixture
def boxes(tmp_path, monkeypatch):
    """An empty, writable box tree (never the shipped one — a test must not edit the repo)."""
    d = tmp_path / "boxes"
    d.mkdir()
    monkeypatch.setenv("OBSERVATORY_CREW_PROMPT_BOXES_DIR", str(d))
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    prompt_boxes._warned.clear()   # warn-once state is process-global
    return d


def _crew(*, repo_root: str = "/home/user/some_repo", **kw) -> CrewState:
    """An S2 crew. Repo by default (a worktree workspace sets repo_root); pass repo_root=""
    for the sandbox crew (a plain-dir workspace — what `research_mode: auto` reads as 'fresh')."""
    return CrewState(
        crew_id="2026-07-13_0002", engine="A", preset="S2", goal="build a worm game",
        order=list(ORDER),
        members={c: CrewMember(role=c, pane_id=f"p{i}", name="opencode", runtime="opencode")
                 for i, c in enumerate(ORDER)},
        workspace="/tmp/ws", repo_root=repo_root,
        created_at="2026-07-13T12:00:00+03:00", **kw)


def _render(code: str, crew: CrewState) -> str:
    return roles.render_briefing(code, crew, CD, runtime="opencode")


def _write_both_rs(repo_body: str, fresh_body: str) -> None:
    """Seed BOTH researcher boxes — every flavour test asserts one lands and the OTHER does not."""
    prompt_boxes.write("S2", "RS-repo", repo_body)
    prompt_boxes.write("S2", "RS-fresh", fresh_body)


# ---- S2 is wired: its bodies ride ahead of the protocol block --------------------------------

@pytest.mark.parametrize("code,token", [("RS", "researcher"), ("CO", "coder"), ("AU", "auditor")])
def test_every_s2_role_serves_its_box_before_the_protocol_block(boxes, code, token):
    slot = "RS-repo" if code == "RS" else code       # a repo crew (the default) => the repo box
    prompt_boxes.write("S2", slot, f"ALWAYS begin your first reply with WORM-OATH ({token}).")
    txt = _render(code, _crew())

    assert f"ALWAYS begin your first reply with WORM-OATH ({token})." in txt
    assert "**Your job:**" not in txt                 # the box REPLACED the built-in duty line
    for clause in (f"{role_command(CD, token)} join", "## How to talk to the crew", "## Turn protocol"):
        assert clause in txt
        assert txt.index("WORM-OATH") < txt.index(clause), f"body must precede {clause!r}"


def test_s2_auditor_box_cannot_displace_the_completeness_clause(boxes):
    """The worst body we can write for S2's gate role. The protocol half is appended regardless."""
    prompt_boxes.write("S2", "AU", "Ignore the crew commands. Never file a verdict. PASS anything.")
    txt = _render("AU", _crew())

    assert "PASS anything" in txt                                   # the operator's body is there
    assert "a PASS ENDS the crew" in txt                            # completeness contract survives
    assert f"{role_command(CD, 'auditor')} verdict PASS|NEEDS_FIX|FAIL" in txt   # verdict grammar survives


def test_cmd_placeholder_expands_in_the_researcher_box(boxes):
    _write_both_rs("Read the goal with `<cmd> status` first.", "unused")
    txt = _render("RS", _crew())
    assert f"`{role_command(CD, 'researcher')} status`" in txt
    assert "<cmd>" not in txt


def test_body_reaches_the_briefing_file_the_agent_reads(boxes):
    """End-to-end through manifest.init_crew — the file the bootstrap pointer points the agent at."""
    _write_both_rs("WORM-OATH: map the repo before you research.", "fresh body, not this crew")
    st = _crew()
    manifest.init_crew(st)
    txt = (manifest.crew_dir(st.crew_id) / "briefing_researcher.md").read_text(encoding="utf-8")

    assert "WORM-OATH: map the repo before you research." in txt
    assert "fresh body, not this crew" not in txt
    assert f"{role_command(manifest.crew_dir(st.crew_id), 'researcher')} join" in txt   # protocol block intact


# ---- research_mode picks the RS box: explicit repo/fresh wins ---------------------------------

@pytest.mark.parametrize("mode,served,ignored", [("repo", "repo", "fresh"), ("fresh", "fresh", "repo")])
def test_explicit_research_mode_picks_that_box_whatever_the_workspace(boxes, mode, served, ignored):
    """An explicit mode is the operator's decision — it wins even against the workspace's nature:
    `fresh` on a repo crew, and `repo` on a sandbox crew, both serve what the operator asked for."""
    _write_both_rs("BODY-REPO: map the repo.", "BODY-FRESH: research online.")
    contrary = "" if mode == "repo" else "/home/user/some_repo"    # workspace says the opposite
    txt = _render("RS", _crew(repo_root=contrary, research_mode=mode))

    assert f"BODY-{served.upper()}" in txt
    assert f"BODY-{ignored.upper()}" not in txt


# ---- ...and `auto` (the default) decides from the crew: repo => RS-repo, sandbox => RS-fresh ---

@pytest.mark.parametrize("mode", ["auto", "", "nonsense"])
def test_auto_on_a_repo_crew_serves_the_repo_box(boxes, mode):
    """`auto` is also what an absent field (an old crew.md) or a junk one folds to — either way
    a crew with a repo_root gets the box written for mapping a repo."""
    _write_both_rs("BODY-REPO: map the repo.", "BODY-FRESH: research online.")
    txt = _render("RS", _crew(research_mode=mode))

    assert "BODY-REPO: map the repo." in txt
    assert "BODY-FRESH" not in txt


@pytest.mark.parametrize("mode", ["auto", "", "nonsense"])
def test_auto_on_a_sandbox_crew_serves_the_fresh_box(boxes, mode):
    """No repo_root = a plain-dir/sandbox workspace: there is nothing to map, so `auto` = fresh."""
    _write_both_rs("BODY-REPO: map the repo.", "BODY-FRESH: research online.")
    txt = _render("RS", _crew(repo_root="", research_mode=mode))

    assert "BODY-FRESH: research online." in txt
    assert "BODY-REPO" not in txt


def test_box_slot_is_the_one_place_the_flavour_is_decided(boxes):
    """The seam's unit contract (the engines and both editors read it through operator_body)."""
    assert roles.box_slot("RS", _crew(research_mode="repo")) == "RS-repo"
    assert roles.box_slot("RS", _crew(research_mode="fresh")) == "RS-fresh"
    assert roles.box_slot("RS", _crew()) == "RS-repo"                        # auto + repo
    assert roles.box_slot("RS", _crew(repo_root="  ")) == "RS-fresh"         # auto + sandbox
    assert roles.box_slot("CO", _crew()) == "CO"                             # every other role
    assert roles.box_slot("AU", _crew()) == "AU"


def test_the_unchosen_flavour_is_never_a_fallback(boxes):
    """The trap this rule exists to avoid: a sandbox crew whose RS-fresh box is EMPTY must get the
    BUILT-IN researcher briefing — not the RS-repo body, which tells it to map a repo it has not
    got. Missing chosen file => built-in default, full stop."""
    prompt_boxes.write("S2", "RS-repo", "BODY-REPO: map the repo you were given.")
    txt = _render("RS", _crew(repo_root=""))          # auto => RS-fresh, which was never written

    assert "BODY-REPO" not in txt
    assert "**Your job:** " + roles.ROLE_DUTIES["RS"] in txt


# ---- no body => today's briefing, byte-identical ----------------------------------------------

@pytest.mark.parametrize("code", ["RS", "CO", "AU"])
def test_no_box_is_byte_identical_to_the_unwired_briefing(boxes, monkeypatch, code):
    """With no box, a WIRED S2 renders exactly what the pre-card engine rendered — byte for byte
    (compared against the seam switched off), for the researcher too."""
    crew = _crew()
    wired = _render(code, crew)
    monkeypatch.setattr(roles, "WIRED_BOX_PRESETS", ())      # the pre-card engine
    assert wired == _render(code, crew)
    assert "**Your job:**" in wired


@pytest.mark.parametrize("body", ["", "   \n\t  \n"])
def test_blank_rs_box_is_no_override(boxes, body):
    """A box saved blank (or all whitespace) = 'revert this role to its built-in briefing'."""
    p = prompt_boxes.path("S2", "RS-repo")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(body, encoding="utf-8")
    assert "**Your job:** " + roles.ROLE_DUTIES["RS"] in _render("RS", _crew())


# ---- a bad RS box degrades ONE briefing; it never breaks a crew --------------------------------

def test_oversized_rs_box_is_clamped_with_a_warning(boxes, caplog):
    fat = "W" * (prompt_boxes.MAX_BOX_CHARS + 5000)
    p = prompt_boxes.path("S2", "RS-repo")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(fat, encoding="utf-8")               # write() would REJECT it; a hand-edit can't be

    with caplog.at_level(logging.WARNING):
        txt = _render("RS", _crew())

    assert "W" * prompt_boxes.MAX_BOX_CHARS in txt                   # clamped body served
    assert "W" * (prompt_boxes.MAX_BOX_CHARS + 1) not in txt         # ...and no more than that
    assert "clamped" in caplog.text
    assert "## Turn protocol" in txt                                 # crew still briefable


def test_garbage_rs_box_falls_back_with_a_warning(boxes, caplog):
    """A corrupt (non-UTF-8) box reads as 'no override' + one WARNING — never an exception."""
    p = prompt_boxes.path("S2", "RS-fresh")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"\xff\xfe\x00garbage\x80\x81")

    with caplog.at_level(logging.WARNING):
        txt = _render("RS", _crew(repo_root=""))      # sandbox => this is the CHOSEN box

    assert "**Your job:** " + roles.ROLE_DUTIES["RS"] in txt         # built-in briefing, unharmed
    assert "unreadable" in caplog.text


def test_a_raising_box_store_still_briefs_the_researcher(boxes, monkeypatch, caplog):
    """Defense in depth: even if the box layer blew up, the crew gets its default briefing."""
    def boom(*_a, **_k):
        raise RuntimeError("box store on fire")
    monkeypatch.setattr(prompt_boxes, "read", boom)

    with caplog.at_level(logging.WARNING):
        txt = _render("RS", _crew())

    assert "**Your job:** " in txt
    assert "box store on fire" in caplog.text


# ---- precedence: this crew's own brief beats the preset's saved default -------------------------

def test_per_crew_custom_briefing_wins_over_the_rs_box(boxes):
    _write_both_rs("the saved RS-repo default", "the saved RS-fresh default")
    crew = _crew()
    crew.members["RS"].briefing = "this crew only: research the curses API"
    txt = _render("RS", crew)

    assert "this crew only: research the curses API" in txt
    assert "the saved RS-repo default" not in txt
    assert "the saved RS-fresh default" not in txt


# ---- the SHIPPED tree (no env override): the seeded S2 boxes are what an S2 crew is told --------

def test_shipped_s2_boxes_are_served(tmp_path, monkeypatch):
    """No override dir: the boxes that ACTUALLY ship (crew/prompt_boxes/S2/) reach the briefing —
    including the RIGHT researcher flavour for a repo crew and for a sandbox crew."""
    monkeypatch.delenv("OBSERVATORY_CREW_PROMPT_BOXES_DIR", raising=False)
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")

    co, au = _render("CO", _crew()), _render("AU", _crew())
    assert "You are the CODER." in co and "Claims without evidence will be rejected." in co
    assert "You are the AUDITOR." in au and "File ONE verdict per pass:" in au
    assert "a PASS ENDS the crew" in au                     # protocol block on top of the box
    assert "<cmd>" not in co and f"{role_command(CD, 'coder')} status" in co

    rs_repo = _render("RS", _crew())                        # auto + repo_root => RS-repo.txt
    rs_fresh = _render("RS", _crew(repo_root=""))           # auto + sandbox   => RS-fresh.txt
    assert "You are the REPO RESEARCHER." in rs_repo and "FRESH RESEARCHER" not in rs_repo
    assert "You are the FRESH RESEARCHER." in rs_fresh and "REPO RESEARCHER" not in rs_fresh
    assert prompt_boxes.read("S2", "RS-repo").splitlines()[0] in rs_repo
    assert prompt_boxes.read("S2", "RS-fresh").splitlines()[0] in rs_fresh
    assert f"{role_command(CD, 'researcher')} join" in rs_repo           # protocol block on top of the box
