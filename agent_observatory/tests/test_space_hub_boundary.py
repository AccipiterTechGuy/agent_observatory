"""Legal seam: public Python may discover Space Hub, never import or load it."""
from __future__ import annotations

import ast
from pathlib import Path


_ROOT = Path(__file__).resolve().parents[1]
_PUBLIC_DIRS = (
    "api",
    "observatory",
    "crew",
    "conveyor_engine",
    "runtime",
    "llm_lab",
    "loop_engine",
    "recorder",
    "train",
    "tools",
    "scripts",
    "tests",
)
_CONNECTOR_FILES = {
    _ROOT / "api" / "space_hub.py",
    _ROOT / "runtime" / "space_hub.py",
    _ROOT / "api" / "gamecraft_foundry.py",
    _ROOT / "runtime" / "gamecraft_foundry.py",
}


def _public_python_files():
    """Exact allowlist: never descend into paid add-ons or vendored siblings."""
    files = list(_ROOT.glob("*.py"))
    for name in _PUBLIC_DIRS:
        directory = _ROOT / name
        if directory.is_dir():
            files.extend(directory.rglob("*.py"))
    return sorted(set(files))


def _imported_root(node):
    if isinstance(node, ast.Import):
        return [alias.name.split(".", 1)[0] for alias in node.names]
    if isinstance(node, ast.ImportFrom) and node.module:
        return [node.module.split(".", 1)[0]]
    return []


def _is_sys_path_target(node):
    return (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "sys"
        and node.attr == "path"
    )


def _sys_path_mutations(tree):
    mutations = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if (
                isinstance(node.func.value, ast.Attribute)
                and _is_sys_path_target(node.func.value)
                and node.func.attr in {"append", "extend", "insert", "remove", "clear", "pop"}
            ):
                mutations.append(node.lineno)
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(_is_sys_path_target(target) for target in targets):
                mutations.append(node.lineno)
    return mutations


def test_public_tree_never_imports_paid_space_hub_and_connector_never_mutates_path():
    """Every allowlisted file must parse; malformed source is an ERROR, never skipped.

    The repository contains older, unrelated executable/test bootstraps which adjust
    ``sys.path``.  The legal boundary asserted here is precise: the two public connector
    modules that know the add-on's path may not mutate import search paths at all, and no
    allowlisted module may import the paid package.
    """
    imports = []
    connector_path_mutations = []
    scanned = _public_python_files()
    assert scanned

    for path in scanned:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if {"space_hub", "gamecraft_foundry"} & set(_imported_root(node)):
                imports.append(f"{path.relative_to(_ROOT)}:{node.lineno}")
        if path in _CONNECTOR_FILES:
            connector_path_mutations.extend(
                f"{path.relative_to(_ROOT)}:{line}" for line in _sys_path_mutations(tree)
            )

    assert imports == []
    assert connector_path_mutations == []
    assert all("space_hub" not in path.relative_to(_ROOT).parts for path in scanned)
    assert all("gamecraft_foundry" not in path.relative_to(_ROOT).parts for path in scanned)
