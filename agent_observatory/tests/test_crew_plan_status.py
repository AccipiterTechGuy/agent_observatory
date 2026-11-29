"""`status` must not feed the goal to a role that comes AFTER the planner (plan-file contract §3).

The briefing was only HALF the channel. The engine's own turn prompt orders every role to run
`<cmd> status` each turn, and the generated dispatcher's status branch dumped crew.md — which
carries the raw goal AND its own competing `# Acceptance` list. So a coder/tester whose briefing
had been given the plan was still being fed the goal on every single turn (audit finding, rework #1
of build order 6/12; the model provably ate it in the live run).

The fix: `write_crew_cli` bakes `--work-order <plan>` into the wrapper of a role after the planner,
and that flag makes `status` print the PLAN pointer and REDACT the goal from the crew.md view.

These tests drive the REAL generated bin/<role> scripts (subprocess) — the exact thing the agent
runs — never a Python re-implementation of them.
"""
from __future__ import annotations

import subprocess

import pytest

from observatory import config
from crew import manifest, roles
from crew.models import CrewState, CrewMember, role_token

# A goal shaped like a real one: multi-line, with its own acceptance list — and a line that LOOKS
# like a YAML key (`Note:` in column 0), which is what a naive line-wise redaction trips over.
GOAL = """# Goal
Build a small, playable SNAKE game as a single file `snake.py`.

- Python 3 standard library ONLY (use `curses`).
Note: the arrow keys steer.

# Acceptance
1. `snake.py` exists in the workspace.
2. `python -m py_compile snake.py` PASSES.
"""

#: Every distinctive fragment of the goal. NONE of these may reach a post-planner role.
GOAL_FRAGMENTS = ("SNAKE game", "stdlib", "curses", "arrow keys steer",
                  "# Acceptance", "py_compile snake.py", "exists in the workspace")


@pytest.fixture
def crew_root(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CREW_RUNS_DIR", tmp_path / "crew_runs")
    return tmp_path


def _crew(tmp, preset="S3", order=("PL", "CO", "TE"), runtime="opencode") -> CrewState:
    return CrewState(
        crew_id="2026-07-14_0002", engine="A", preset=preset, goal=GOAL, order=list(order),
        members={c: CrewMember(role=c, pane_id=f"p{i}", name="opencode", runtime=runtime)
                 for i, c in enumerate(order)},
        workspace=str(tmp / "ws"), created_at="2026-07-14T02:00:00+03:00")


def _status(state: CrewState, code: str) -> str:
    """Run the REAL generated wrapper the agent runs: bin/<token> status."""
    cli = manifest.crew_dir(state.crew_id) / "bin" / role_token(code)
    r = subprocess.run([str(cli), "status"], capture_output=True, text=True, check=True, encoding="utf-8")
    return r.stdout


# ---- the leak the audit found is closed ------------------------------------------------------

@pytest.mark.parametrize("code", ["CO", "TE"])
def test_status_feeds_no_goal_text_to_a_role_after_the_planner(crew_root, code):
    st = _crew(crew_root)
    manifest.init_crew(st)

    out = _status(st, code)

    for frag in GOAL_FRAGMENTS:
        assert frag not in out, f"{code}'s status still feeds the goal ({frag!r})"


@pytest.mark.parametrize("code", ["CO", "TE"])
def test_status_points_a_role_after_the_planner_at_the_plan(crew_root, code):
    """Redacting is only half a fix — the role still needs to be told where its work order IS."""
    st = _crew(crew_root)
    manifest.init_crew(st)

    out = _status(st, code)

    assert f"work order: {manifest.crew_dir(st.crew_id)}/PLAN.md" in out
    assert "the plan IS the goal" in out


def test_status_still_shows_the_crew_state_it_always_showed(crew_root):
    """Only the GOAL is redacted: the role still gets the crew's state and its recent log."""
    st = _crew(crew_root)
    manifest.init_crew(st)
    subprocess.run([str(manifest.crew_dir(st.crew_id) / "bin" / "planner"), "log", "plan ready"],
                   check=True)

    out = _status(st, "CO")

    for kept in ("crew_id: 2026-07-14_0002", "preset: S3", "engine: A", "status: forming"):
        assert kept in out
    assert "--- recent log ---" in out
    assert "plan ready" in out            # the log is untouched — that is what status is FOR


def test_the_planner_itself_still_gets_the_goal(crew_root):
    """The planner is the ONE role that must see the goal — it is what it turns into the plan."""
    out = _status(_init(crew_root), "PL")

    assert "SNAKE game" in out
    assert "# Acceptance" in out
    assert "work order:" not in out


def _init(tmp, **kw) -> CrewState:
    st = _crew(tmp, **kw)
    manifest.init_crew(st)
    return st


# ---- a crew with no planner is byte-identical to before --------------------------------------

@pytest.mark.parametrize("preset,order", [("S1", ("CO", "AU")), ("S2", ("RS", "CO", "AU"))])
def test_a_planner_less_preset_keeps_todays_status_exactly(crew_root, preset, order):
    """No PL => no work order => the old status: the goal, in full, for every role (unchanged)."""
    st = _init(crew_root, preset=preset, order=order)

    for code in order:
        out = _status(st, code)
        assert "SNAKE game" in out
        assert "# Acceptance" in out
        assert "work order:" not in out
        # ...and the wrapper the engine execs is the one it always was
        wrapper = (manifest.crew_dir(st.crew_id) / "bin" / role_token(code)).read_text(encoding="utf-8")
        assert "--work-order" not in wrapper


def test_only_roles_after_the_planner_carry_the_work_order_flag(crew_root):
    """The flag is the whole switch, so pin exactly who gets it: everyone after PL, nobody else."""
    st = _init(crew_root)
    flagged = {c for c in st.order
               if "--work-order" in (manifest.crew_dir(st.crew_id) / "bin"
                                     / role_token(c)).read_text(encoding="utf-8")}

    assert flagged == {"CO", "TE"}
    assert all(roles.is_after_plan(c, st) for c in flagged)


# ---- the jailed (lean) soldier gets the IN-JAIL plan path -------------------------------------

def test_a_lean_role_after_the_planner_is_pointed_at_the_in_jail_plan(crew_root):
    """A jailed soldier has no host crew dir in its namespace — its wrapper must carry the plan's
    bind path (/workspace/.crew/state/PLAN.md), like every other path in that wrapper."""
    st = _crew(crew_root)
    st.members["CO"].runtime = "local"
    manifest.init_crew(st)

    wrapper = (manifest.crew_dir(st.crew_id) / "bin" / "coder").read_text(encoding="utf-8")

    assert '--work-order "/workspace/.crew/state/PLAN.md"' in wrapper
    assert str(manifest.crew_dir(st.crew_id)) not in wrapper   # no host path leaks into the jail
