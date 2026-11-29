"""⚖ SEPARATION CONTRACT lock: no module under ``conveyor_engine/`` touches ``crew``.

The train's engine is an EXTRACTION, never an import: later bites COPY-adapt the proven
pieces of ``crew/engine_a.py`` into ``conveyor_engine/`` and then live a separate life,
so a ``crew/`` refactor can never break the train and vice versa (CREW_TRAIN_PLAN.md
§"⚖ SEPARATION CONTRACT", §"THE CONVEYOR ENGINE"). We assert it STRUCTURALLY (AST) so a
future change can't silently re-introduce a crew import — this test is permanent.

Method (mirrors ``tests/test_no_agent_folder_reads.py``): AST-walk every ``.py`` under
``conveyor_engine/`` and FAIL on any ``import crew`` / ``from crew import …`` / bare
``crew.*`` attribute reference. Comments and docstrings may freely DISCUSS crew (they
are not import/attribute nodes) — only real code counts.
"""
from __future__ import annotations

import ast
import pathlib

import pytest

# tests/ -> package root -> conveyor_engine/
_ROOT = pathlib.Path(__file__).resolve().parent.parent
_ENGINE_DIR = _ROOT / "conveyor_engine"


def _py_files():
    # Root-relative parts ONLY: matching absolute parts is the vacuous-green incident
    # class (a checkout living under a skipped name scans zero files and passes).
    return sorted(p for p in _ENGINE_DIR.rglob("*.py")
                  if "__pycache__" not in p.relative_to(_ENGINE_DIR).parts)


def test_engine_package_exists():
    files = _py_files()
    assert files, "no conveyor_engine/*.py found — wrong path?"
    names = {p.name for p in files}
    for expected in ("__init__.py", "picker.py", "repo_probe.py", "transitions.py"):
        assert expected in names, f"conveyor_engine/{expected} missing"


def test_the_sweep_walks_the_tree_it_claims():
    """Named anchors prove the walk reaches somewhere; the recount proves it reaches
    EVERYWHERE it should and nowhere it should not — equality with an independent
    os.walk enumeration (pruned by bare dir name), failing in BOTH directions."""
    from sweep_recount import assert_sweep_matches_recount, recount_tree_files

    assert_sweep_matches_recount(
        _py_files(),
        recount_tree_files([_ENGINE_DIR], suffixes=(".py",),
                           prune_dir_names={"__pycache__"}),
        what="the conveyor-separation sweep")


def _is_crew(mod: str) -> bool:
    """True for the ``crew`` package or any ``crew.<sub>`` submodule (not ``crewfoo``)."""
    return mod == "crew" or mod.startswith("crew.")


@pytest.mark.parametrize("path", _py_files(), ids=lambda p: p.name)
def test_module_never_touches_crew(path):
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for node in ast.walk(tree):
        # import crew / import crew.engine_a
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not _is_crew(alias.name), (
                    f"{path.name} imports {alias.name!r} — ⚖ SEPARATION CONTRACT forbids "
                    f"conveyor_engine from importing crew")
        # from crew import … / from crew.engine_a import …
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            # A relative import (level>0) can never resolve to the top-level ``crew`` pkg.
            if node.level == 0:
                assert not _is_crew(mod), (
                    f"{path.name} does `from {mod} import …` — ⚖ SEPARATION CONTRACT forbids "
                    f"conveyor_engine from importing crew")
        # bare ``crew.<x>`` attribute reference in code (e.g. crew.engine_a.run)
        elif isinstance(node, ast.Attribute):
            base = node.value
            assert not (isinstance(base, ast.Name) and base.id == "crew"), (
                f"{path.name} references `crew.{node.attr}` — ⚖ SEPARATION CONTRACT forbids "
                f"conveyor_engine from touching crew")
