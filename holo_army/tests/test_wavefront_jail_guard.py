"""Wavefront jail regressions — the 2026-07-18 gemma incident (nine ✓ `ls .` calls, then max_steps).

Three defects, one test each (plus the loop's own bound):

  1. PRIMARY — `ls` blanked a populated jail. The workspace was NOT its own git repo, so
     `git check-ignore` resolved against the ENCLOSING repo, whose `.gitignore` ignores the jail dir
     — every entry came back "ignored". Fixed by scoping the filter to the workspace's own repo root.
  2. SECONDARY — the loop bounds only counted FAILED calls, so N identical SUCCESSFUL calls spun to
     the step cap. Fixed by a repeat breaker (same tool + args + observation).
  3. TERTIARY — "where am I" was unanswerable without the approval-gated `bash pwd`. Fixed by the
     system prompt's workspace root + an `ls` header naming the listed directory.

Real fs, real git, real subprocesses. The one stub is a client forced to emit the same call forever —
that is the loop behaviour under test, not model behaviour.
"""
from __future__ import annotations

import subprocess

from holo_army.wavefront.gate import Gate
from holo_army.wavefront.loop.controller import new_session, run_turn
from holo_army.wavefront.model.caps import Caps
from holo_army.wavefront.model.client import Reply, ToolCall
from holo_army.wavefront.prompt import build_system_prompt
from holo_army.wavefront.tools import ToolContext, build_core_registry
from holo_army.wavefront.transcript import read_events


def _ctx(workspace):
    return ToolContext(workspace=workspace, gate=Gate(workspace, auto_approve_exec=True))


def _ls(workspace, args=None):
    return build_core_registry().get("ls").handler(args or {}, _ctx(workspace))


# --------------------------------------------------------------------- 1. gitignore blackout
def test_jail_inside_ignored_dir_of_outer_repo_still_lists_its_files(repo_fixture):
    """The exact incident: a jail nested in an outer repo's ignored directory must list its files."""
    outer = repo_fixture({".gitignore": "/jail/\n", "README.md": "outer\n"})
    jail = outer / "jail"
    jail.mkdir()
    (jail / "snake_game.py").write_text("# snake\n")
    (jail / "launcher.py").write_text("# launch\n")
    (jail / "assets").mkdir()

    # Pre-condition — the hazard is REAL here: the outer repo does consider the jail's files ignored.
    probe = subprocess.run(
        ["git", "-C", str(jail), "check-ignore", "-q", str(jail / "snake_game.py")],
        capture_output=True,
    )
    assert probe.returncode == 0, "fixture no longer reproduces the enclosing-repo ignore"

    out = _ls(jail)
    lines = out.splitlines()
    assert "snake_game.py" in lines, out
    assert "launcher.py" in lines, out
    assert "assets/" in lines, out
    assert "(empty)" not in out, out


def test_workspace_that_owns_its_gitignore_still_filters(repo_fixture):
    """The fix is scoped, not a blanket removal: a workspace that IS a repo root still honours it."""
    repo = repo_fixture({".gitignore": "secret.txt\n", "secret.txt": "x\n", "visible.txt": "y\n"})
    lines = _ls(repo).splitlines()
    assert "visible.txt" in lines
    assert "secret.txt" not in lines
    assert ".git" not in lines


# --------------------------------------------------------------------- 3. answerable location
def test_ls_header_names_the_listed_directory(repo_fixture):
    repo = repo_fixture({"a.txt": "x\n", "pkg/mod.py": "y\n"})
    assert _ls(repo).splitlines()[0] == ".:", _ls(repo)
    assert _ls(repo, {"path": "pkg"}).splitlines()[0] == "pkg:", _ls(repo, {"path": "pkg"})


def test_empty_dir_still_reports_where_it_looked(repo_fixture):
    repo = repo_fixture({"a.txt": "x\n"})
    (repo / "hollow").mkdir()
    out = _ls(repo, {"path": "hollow"})
    assert out.splitlines()[0] == "hollow:" and "(empty)" in out, out


def test_where_am_i_is_answerable_without_a_gated_call(repo_fixture):
    """The workspace root reaches the model through the prompt, resolved at spawn — not hardcoded."""
    jail = repo_fixture({"a.txt": "x\n"})
    prompt = build_system_prompt(build_core_registry(), workspace=str(jail))
    assert str(jail) in prompt, prompt
    assert "where am I" in prompt  # the rule that tells the model not to shell out for it
    # and the ungated `ls` alone also names the directory it listed
    assert _ls(jail).splitlines()[0] == ".:"


# --------------------------------------------------------------------- 2. identical-✓-spin breaker
class _AlwaysSameLsClient:
    """Emits the identical successful `ls` call forever — the gemma spin, deterministically."""
    base_url = "http://127.0.0.1:8090/v1"

    def complete(self, messages, tools=None):
        return Reply(text=None, tool_calls=[ToolCall(id="c", name="ls", arguments={"path": "."})])


def _spin_session(repo, tmp_path):
    caps = Caps(model="stub", family="qwen", native_tools=True, source="props")
    return new_session(repo, sessions_root=tmp_path / "sessions", caps=caps,
                       client=_AlwaysSameLsClient())


def test_identical_successful_calls_terminate_on_no_progress(repo_fixture, tmp_path):
    repo = repo_fixture({"a.txt": "x\n"})
    s = _spin_session(repo, tmp_path)
    res = run_turn(s, "show me my location", max_steps=40, no_progress_limit=4)

    assert res.stop_reason == "no_progress", res
    assert res.steps < 40, f"burned the step cap instead of tripping the guard: {res}"

    evs = read_events(s.store.path)
    results = [e for e in evs if e["type"] == "tool_result"]
    assert all(e.get("ok") for e in results), "the spin must be made of SUCCESSFUL calls"
    assert any(e.get("repeat_spin") for e in results), "no repeat was flagged in the transcript"

    # the corrective note reached the model, in the durable transcript
    notes = [e for e in results if "you already ran exactly this" in
             e["message"]["content"].lower()]
    assert notes, [e["message"]["content"] for e in results]

    # conservative: the first two identical calls are NOT penalised
    assert not results[0].get("repeat_spin") and not results[1].get("repeat_spin")
    assert results[2].get("repeat_spin") is True


class _VaryingArgsClient:
    """Same tool, DIFFERENT arguments each turn — real progress, must never be penalised."""
    base_url = "http://127.0.0.1:8090/v1"

    def __init__(self):
        self.n = 0

    def complete(self, messages, tools=None):
        self.n += 1
        if self.n > 4:
            return Reply(text=None, tool_calls=[ToolCall(id="f", name="finish",
                                                         arguments={"summary": "done"})])
        return Reply(text=None, tool_calls=[ToolCall(id=f"c{self.n}", name="read_file",
                                                     arguments={"path": f"f{self.n}.txt"})])


def test_different_arguments_are_progress_and_are_not_penalised(repo_fixture, tmp_path):
    repo = repo_fixture({f"f{i}.txt": f"content {i}\n" for i in range(1, 5)})
    caps = Caps(model="stub", family="qwen", native_tools=True, source="props")
    s = new_session(repo, sessions_root=tmp_path / "sessions", caps=caps,
                    client=_VaryingArgsClient())
    res = run_turn(s, "read the four files", max_steps=12, no_progress_limit=4)

    assert res.stop_reason == "finish", res
    results = [e for e in read_events(s.store.path) if e["type"] == "tool_result"]
    assert not any(e.get("repeat_spin") for e in results), "distinct args were wrongly penalised"
