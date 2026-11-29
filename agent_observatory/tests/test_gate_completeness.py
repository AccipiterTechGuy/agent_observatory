"""The gate must cover every root ``testpaths`` names — ``conftest.py`` at the package root.

WHY THIS FILE EXISTS. ``pytest.ini`` lists two roots, and the second one is there because a guard
existed that nothing ran:

    "loop_engine ships its tests INSIDE the package ... They were therefore never collected by a
     bare `pytest` run — including the keep-going integration regression this card exists to add,
     which is not a regression guard if nothing runs it."

A path argument silently undoes that. `pytest tests/` collects 201 fewer tests than `pytest` and
prints the same green line. It has already produced one false gate reading in this run, caught
only because the baseline happened to be written down.

WHAT IS GRADED, and the split matters. The helpers are executed directly, but helpers passing is
not the claim — the claim is that a real pytest run FAILS. So the end-to-end tests copy the real
``conftest.py`` into a throwaway two-root project and run pytest against it in a subprocess,
reading the EXIT STATUS, which is the thing a gate reader trusts and the thing the green summary
line lied about.
"""
from __future__ import annotations

import configparser
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

PKG_ROOT = Path(__file__).resolve().parent.parent
ROOT_CONFTEST = PKG_ROOT / "conftest.py"


def _load():
    """Import the root conftest by path — `import conftest` would be ambiguous with tests/."""
    spec = importlib.util.spec_from_file_location("_root_conftest_under_test", ROOT_CONFTEST)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


gate = _load()


# --- the decision ----------------------------------------------------------------------

@pytest.mark.parametrize("nodeids,expected", [
    ([], ["tests", "loop_engine/tests"]),
    (["tests/test_a.py::test_x"], ["loop_engine/tests"]),
    (["loop_engine/tests/test_b.py::test_y"], ["tests"]),
    (["tests/test_a.py::test_x", "loop_engine/tests/test_b.py::test_y"], []),
    # A nested path still counts for the root it is under.
    (["loop_engine/tests/deep/test_c.py::test_z"], ["tests"]),
    # THE SHADOWING CASE, and the first version of it graded nothing: I wrote
    # "loop_engine/tests/... must not be read as covering tests", which no prefix rule would ever
    # get wrong — "loop_engine/..." does not start with "tests". A revert that removed the path
    # boundary passed anyway, which is how it was caught. The direction that CAN fail is a
    # sibling whose name merely begins with a root's.
    (["tests_helpers/test_c.py::test_z"], ["tests", "loop_engine/tests"]),
    (["loop_engine/tests_helpers/test_c.py::test_z"], ["tests", "loop_engine/tests"]),
    # A directory node id, which is what a collect-only run yields for an empty package.
    (["tests", "loop_engine/tests"], []),
])
def test_which_roots_a_run_actually_covered(nodeids, expected):
    assert gate.roots_missing_from(nodeids, ["tests", "loop_engine/tests"]) == expected


@pytest.mark.parametrize("args,narrow,why", [
    ([], False, "a bare run IS the gate"),
    (["-q"], False, "an output flag is not a selection"),
    (["tests"], False, "THE CASE THIS EXISTS FOR — a directory looks like the gate and is not"),
    (["tests/"], False, "trailing slash, same gesture"),
    (["loop_engine/tests"], False, "the other half is just as incomplete"),
    (["tests/test_chain_ownership.py"], True, "a file is somebody working"),
    (["tests/test_chain_ownership.py::test_one"], True, "a node id even more so"),
    (["-k", "chain"], True, "-k asked for a subset out loud"),
    (["-m", "arena"], True, "so did -m"),
    (["--lf"], True, "last-failed is a subset by construction"),
    (["-q", "--collect-only", "tests"], False,
     "MEASURING the gate is exactly when the wrong invocation misleads"),
])
def test_a_subset_asked_for_out_loud_is_not_a_failed_gate(args, narrow, why):
    assert gate.is_narrow_invocation(args) is narrow, why


def test_the_message_names_the_root_that_contributed_nothing():
    msg = gate.gate_message(["loop_engine/tests"], ["tests", "loop_engine/tests"])
    assert "loop_engine/tests" in msg
    assert "1 of 2" in msg, "a reader cannot act on 'something is missing'"


def test_the_headline_distinguishes_a_failed_gate_from_a_deliberate_subset():
    """Both situations print a block. If both said INCOMPLETE GATE the reader would learn to
    skip the words, and then the one that matters reads exactly like the one that does not."""
    roots = ["tests", "loop_engine/tests"]
    assert "INCOMPLETE GATE" in gate.gate_message(["tests"], roots, fatal=True)
    assert "INCOMPLETE GATE" not in gate.gate_message(["tests"], roots, fatal=False)
    assert "PARTIAL RUN" in gate.gate_message(["tests"], roots, fatal=False)


# --- the real thing --------------------------------------------------------------------

def _project(tmp_path):
    """A throwaway two-root project carrying the REAL conftest."""
    (tmp_path / "alpha").mkdir()
    (tmp_path / "beta" / "tests").mkdir(parents=True)
    (tmp_path / "alpha" / "test_alpha.py").write_text("def test_a(): pass\n", encoding="utf-8")
    (tmp_path / "beta" / "tests" / "test_beta.py").write_text("def test_b(): pass\n",
                                                              encoding="utf-8")
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\ntestpaths = alpha beta/tests\n", encoding="utf-8")
    (tmp_path / "conftest.py").write_text(ROOT_CONFTEST.read_text(encoding="utf-8"),
                                          encoding="utf-8")
    return tmp_path


def _run(project, *args):
    return subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *args],
                          cwd=str(project), capture_output=True, text=True, timeout=180, encoding="utf-8")


def test_a_bare_run_covers_both_roots_and_says_nothing(tmp_path):
    """The control. A check that fires on the correct invocation is worse than no check."""
    out = _run(_project(tmp_path))
    assert out.returncode == 0, out.stdout + out.stderr
    assert "INCOMPLETE GATE" not in out.stdout
    assert "2 passed" in out.stdout


def test_a_directory_argument_FAILS_the_run_it_would_otherwise_pass(tmp_path):
    """THE DEFECT, executed. Every test that ran, passed — and the run must still not be green,
    because half the suite was never collected and the summary line does not say so."""
    out = _run(_project(tmp_path), "alpha")
    assert "1 passed" in out.stdout, "the tests it did run all passed — that is the point"
    assert out.returncode == gate.EXIT_INCOMPLETE_GATE, (
        f"exit {out.returncode}: a run missing a whole testpaths root reported success\n"
        + out.stdout)
    assert "INCOMPLETE GATE" in out.stdout
    assert "beta/tests" in out.stdout, "it did not name the root that contributed nothing"


def test_the_verdict_is_the_LAST_line_and_not_only_the_one_above_the_summary(tmp_path):
    """THE SECOND HALF OF THE DEFECT, and an audit had to point it out. pytest prints its summary
    after every terminal-summary hook, so the explanation was above the fold — and every gate
    command in this run, on both sides, ends in `| tail -1`. A reader piping the run saw

        4739 passed, 13 skipped, 70 deselected, 2 xfailed

    and nothing else. The exit status was already right and nothing said to read it. So the fatal
    verdict is also emitted from pytest_unconfigure, which runs after the reporter is done."""
    out = _run(_project(tmp_path), "alpha")
    lines = [ln for ln in out.stdout.splitlines() if ln.strip()]
    assert "INCOMPLETE GATE" in lines[-1], (
        f"the last line was {lines[-1]!r} — a reader piping to `tail -1` sees a green summary")
    assert "exit 6" in lines[-1] and "NOT a pass" in lines[-1]
    assert "beta/tests" in lines[-1], "the last line does not say WHICH root was missing"


def test_a_deliberate_subset_does_not_push_a_line_below_the_summary(tmp_path):
    """Noise is how a reader learns to stop looking. The everyday narrow run keeps pytest's own
    summary as its last line; only the fatal case takes it."""
    project = _project(tmp_path)
    for args in (("alpha/test_alpha.py",), ()):
        out = _run(project, *args)
        last = [ln for ln in out.stdout.splitlines() if ln.strip()][-1]
        assert "passed" in last, f"{args or 'bare run'} ended with {last!r}"
        assert "INCOMPLETE GATE" not in last


def test_the_other_root_alone_fails_the_same_way(tmp_path):
    out = _run(_project(tmp_path), "beta/tests")
    assert out.returncode == gate.EXIT_INCOMPLETE_GATE, out.stdout
    assert "alpha" in out.stdout


def test_naming_a_file_is_reported_and_not_failed(tmp_path):
    """The everyday case. If this failed, the check would be switched off within a day and then
    it would be worth nothing."""
    out = _run(_project(tmp_path), "alpha/test_alpha.py")
    assert out.returncode == 0, out.stdout + out.stderr
    assert "partial run" in out.stdout, "it should still SAY the run was partial"
    assert "INCOMPLETE GATE" not in out.stdout


def test_a_real_failure_keeps_its_own_exit_status(tmp_path):
    """The gate check may only turn a pass into a failure. A run that failed on its own must not
    have its result replaced by this one — the reader would chase the wrong thing."""
    project = _project(tmp_path)
    (project / "alpha" / "test_bad.py").write_text("def test_bad(): assert False\n",
                                                   encoding="utf-8")
    out = _run(project, "alpha")
    assert out.returncode == 1, f"exit {out.returncode} — a real failure was masked\n{out.stdout}"


def test_the_selection_flag_is_read_from_the_command_line_not_from_addopts(tmp_path):
    """pytest.ini here carries no -m, but the real one does (`-m "not arena and not
    live_suite"`). If the narrowing check read the merged options instead of the command line,
    every run of the real suite would count as narrow and this whole file would grade nothing."""
    project = _project(tmp_path)
    (project / "pytest.ini").write_text(
        '[pytest]\ntestpaths = alpha beta/tests\naddopts = -m "not nothing"\n', encoding="utf-8")
    (project / "alpha" / "test_alpha.py").write_text(
        "import pytest\n\n\ndef test_a(): pass\n", encoding="utf-8")
    out = _run(project, "alpha")
    assert out.returncode == gate.EXIT_INCOMPLETE_GATE, (
        "an addopts -m made the run look deliberately narrow\n" + out.stdout)


# --- and the check must be able to fire on THIS project --------------------------------

def _testpaths():
    cfg = configparser.ConfigParser(allow_no_value=True, inline_comment_prefixes=None,
                                    comment_prefixes=(";",))
    cfg.read(PKG_ROOT / "pytest.ini", encoding="utf-8")
    return cfg["pytest"]["testpaths"].split()


def test_this_suite_still_has_more_than_one_root_for_the_check_to_be_about():
    """A check that cannot fail is not a check. With a single testpaths root every invocation
    covers it and none of the above can ever fire again — so the day someone folds loop_engine's
    tests back in, this fails and asks whether the guard is still wanted."""
    roots = _testpaths()
    assert len(roots) >= 2, (
        f"testpaths is down to {roots} — the incomplete-gate check can no longer fire. "
        f"Remove it deliberately or keep the second root.")
    assert "loop_engine/tests" in roots


def test_every_root_holds_tests_that_a_bare_run_would_actually_select():
    """The other way this goes quiet: a root that is EMPTY contributes nothing on a correct
    invocation, so a bare `pytest` would fail the gate it is supposed to pass. An empty
    collection satisfies every 'for each' loop vacuously — including this one."""
    from sweep_recount import assert_sweep_matches_recount, recount_tree_files

    for root in _testpaths():
        files = sorted((PKG_ROOT / root).glob("test_*.py"))
        assert files, f"testpaths names {root}, which holds no test modules"
        assert_sweep_matches_recount(
            files,
            {p for p in recount_tree_files([PKG_ROOT / root], suffixes=(".py",),
                                           recursive=False)
             if p.name.startswith("test_")},
            what=f"the {root} test-module glob")
