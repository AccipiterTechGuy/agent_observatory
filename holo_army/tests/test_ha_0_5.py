"""HA-T-0.5 — the SEARCH/REPLACE edit engine (the reliability core), on REAL files + the REAL model.

Table-driven over the cascade tiers and guard rails (deterministic, real files via ``repo_fixture``):
  * exact match            → applied byte-for-byte (tier ``exact``);
  * whitespace drift        → applied via tier ``whitespace``;
  * ``...``-elision         → applied via tier ``dotdotdot``;
  * ambiguous (>1 match)    → REFUSED, file unchanged;
  * no-op (SEARCH==REPLACE) → REFUSED;
  * total miss              → "Did you mean" + the nearest real lines (difflib).

Plus the real-model e2e on :8090:
  * the model renames a function via a real SEARCH/REPLACE `edit_file` call (bytes change on disk);
  * a deliberately-stale first SEARCH (a real miss) is recovered by the next-turn "did you mean"
    reflection — this is where HA-0.2's deferred "wrong SEARCH self-corrects within <=3 reflections"
    actually lands.
"""
from __future__ import annotations

import pytest

from holo_army.wavefront.edit.apply import apply_edit
from holo_army.wavefront.gate import Gate
from holo_army.wavefront.loop import controller as ctrl
from holo_army.wavefront.loop.controller import new_session, run_turn
from holo_army.wavefront.loop.reflect import corrective_observation
from holo_army.wavefront.model.client import Reply
from holo_army.wavefront.tools import ToolContext
from holo_army.wavefront.tools.edit_tool import SPECS as EDIT_SPECS
from holo_army.wavefront.tools.edit_tool import edit_file
from holo_army.wavefront.tools.fs import SPECS as FS_SPECS
from holo_army.wavefront.tools.finish import SPECS as FINISH_SPECS
from holo_army.wavefront.tools.parse import Action
from holo_army.wavefront.tools.registry import Registry
from holo_army.wavefront.transcript import read_events

CLEAN_STOPS = {"finish", "no_action"}


def _ctx(repo):
    return ToolContext(workspace=repo, gate=Gate(repo))


# --------------------------------------------------------------------------- cascade tiers (real fs)
@pytest.mark.parametrize(
    "initial, search, replace, expect_file, expect_tier",
    [
        # exact, byte-for-byte
        ("alpha\nbeta\ngamma\n", "beta\n", "BETA\n", "alpha\nBETA\ngamma\n", "exact"),
        # whitespace drift: SEARCH lacks the file's 4-space indent → re-indented on apply
        ("def f():\n    return x\n", "return x\n", "return y\n", "def f():\n    return y\n", "whitespace"),
        # ...-elision over an unchanged middle
        ("head\nm1\nm2\ntail\n", "head\n...\ntail\n", "HEAD\n...\nTAIL\n", "HEAD\nm1\nm2\nTAIL\n", "dotdotdot"),
    ],
)
def test_ha_t_0_5_cascade_applies(repo_fixture, initial, search, replace, expect_file, expect_tier):
    repo = repo_fixture({"f.txt": initial})
    msg = edit_file({"path": "f.txt", "search": search, "replace": replace}, _ctx(repo))
    assert f"matched via {expect_tier}" in msg, msg
    assert (repo / "f.txt").read_text() == expect_file


@pytest.mark.parametrize(
    "initial, search, replace, expect_status",
    [
        ("x\nx\n", "x\n", "y\n", "ambiguous"),       # >1 exact match → refuse
        ("only\n", "only\n", "only\n", "no-op"),     # SEARCH==REPLACE → refuse
    ],
)
def test_ha_t_0_5_guard_rails_refuse_unchanged(repo_fixture, initial, search, replace, expect_status):
    repo = repo_fixture({"f.txt": initial})
    msg = edit_file({"path": "f.txt", "search": search, "replace": replace}, _ctx(repo))
    assert msg.startswith("error:")
    assert (repo / "f.txt").read_text() == initial, "guard rail must leave the file UNCHANGED"
    # status word appears in the teaching message
    assert ("ambiguous" in msg) if expect_status == "ambiguous" else ("no-op" in msg)


def test_ha_t_0_5_total_miss_did_you_mean(repo_fixture):
    initial = "def calculate(a, b):\n    return a + b\n"
    repo = repo_fixture({"f.txt": initial})
    msg = edit_file({"path": "f.txt", "search": "    return a - b\n", "replace": "    return a * b\n"},
                    _ctx(repo))
    assert msg.startswith("error:") and "Did you mean" in msg
    # the nearest real line from the file is surfaced (difflib), and the file is untouched
    assert "return a + b" in msg
    assert (repo / "f.txt").read_text() == initial


def test_ha_t_0_5_no_silent_edit_distance(repo_fixture):
    """Precision-over-wrong-location: a near (but not whitespace/dots) miss is REFUSED, never guessed."""
    initial = "value = 1000\n"
    repo = repo_fixture({"f.txt": initial})
    res = apply_edit(initial, "value = 1001\n", "value = 2000\n")
    assert not res.ok and res.status == "miss"  # one digit off → miss, NOT a fuzzy replace


# --------------------------------------------------------------------------- real-model e2e (:8090)
def _edit_registry() -> Registry:
    """read_file + edit_file + finish only — forces the model down the SEARCH/REPLACE path."""
    reg = Registry()
    reg.register_many([*FS_SPECS, *EDIT_SPECS, *FINISH_SPECS])
    return reg


def test_ha_t_0_5_real_model_renames_via_search_replace(repo_fixture, require_live_model, tmp_path):
    caps = require_live_model
    repo = repo_fixture({"app.py": "def foo(x):\n    return x + 1\n\n\nprint(foo(3))\n"})
    s = new_session(repo, sessions_root=tmp_path / "s", caps=caps,
                    registry=_edit_registry(), auto_approve_exec=True)

    res = run_turn(
        s,
        "Rename the function `foo` to `bar` in app.py: change its definition (and the call if you can) "
        "using the edit_file tool. Read the file first to copy exact text. Then call finish.",
        max_steps=12,
        max_reflections=3,
    )

    content = (repo / "app.py").read_text()
    assert res.stop_reason in CLEAN_STOPS, res
    assert "def bar(" in content, content        # a real SEARCH/REPLACE edit landed
    assert "def foo(" not in content, content     # the definition was actually renamed
    # an edit_file tool result actually succeeded
    assert any(e.get("type") == "tool_result" and e.get("name") == "edit_file" and e.get("ok")
               for e in read_events(s.store.path))


def test_ha_t_0_5_stale_search_self_corrects_within_bound(repo_fixture, require_live_model, tmp_path):
    """Deferred from HA-0.2: seed a deliberately-wrong SEARCH (a real miss → 'did you mean'),
    then prove the REAL model self-corrects within <=3 reflections and lands the edit."""
    caps = require_live_model
    repo = repo_fixture({"calc.py": "def add(a, b):\n    return a + b\n"})
    s = new_session(repo, sessions_root=tmp_path / "s", caps=caps,
                    registry=_edit_registry(), auto_approve_exec=True)

    # --- seed a wrong SEARCH through the loop's OWN machinery (real edit engine miss) ---
    ctrl._add(s, {"role": "user", "content": "Change the '+' in calc.py to '*'."}, "user")
    wrong = Action(name="edit_file", source="json", id="call_seed",
                   arguments={"path": "calc.py", "search": "return a - b", "replace": "return a * b"})
    ctrl._add(s, ctrl._assistant_message(Reply(text=None), wrong), "assistant")
    obs, failed = ctrl._execute(s, wrong)
    assert failed and "Did you mean" in obs        # real recovery message from a real miss
    teach = corrective_observation(wrong.name, obs)
    ctrl._add(s, ctrl._tool_result_message(wrong, teach), "tool_result", name="edit_file", ok=False)

    # --- the live model recovers from the 'did you mean' and lands the correct edit ---
    res = run_turn(
        s,
        "Your previous edit_file SEARCH did not match the file. Read calc.py, copy the EXACT line, "
        "then use edit_file to change the '+' to '*'. Then call finish.",
        max_steps=8,
        max_reflections=3,
    )

    assert res.stop_reason in CLEAN_STOPS, f"model did not self-correct cleanly: {res}"
    assert "a * b" in (repo / "calc.py").read_text()  # the corrected edit landed

    evs = read_events(s.store.path)
    seed_fail = [e for e in evs if e["type"] == "tool_result" and e.get("ok") is False]
    assert seed_fail, "the seeded wrong SEARCH did not produce a teaching tool_result"
    assert len(seed_fail) <= 3 + 1, "reflection ran past its bound"
    assert any(e.get("name") == "edit_file" and e.get("ok") for e in evs), "no successful edit after recovery"
