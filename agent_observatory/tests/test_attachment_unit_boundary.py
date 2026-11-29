"""The screenshot unit's import boundary (``attachment_store/ARCHITECTURE.md`` rules 1–3).

AST-based, so a violation is reported as ``file:line`` and a docstring that merely MENTIONS a
module never trips it. ``find_violations`` takes the tree to scan, so the tests below also prove
the check FAILS on a planted violation (it is not vacuously green).
"""
from __future__ import annotations

import ast
import os
from pathlib import Path

import pytest

PKG = Path(__file__).resolve().parent.parent          # agent_observatory/
FACADE = {"save", "save_batch", "thumbnail", "discard", "support", "os_reason", "prepare_turn",
          "settle_turn", "summary", "clear_sent", "retention_days", "limits", "AttachmentError"}
UNIT = "attachment_store"
#: what the unit may NOT import: the web layer, the Station, the browser assets, and any HTTP /
#: GTK / ptyd I/O. ``observatory`` is allowed only as ``observatory.platform``.
UNIT_FORBIDDEN_TOP = {"api", "heads", "static", "templates", "fastapi", "starlette", "httpx",
                      "requests", "urllib3", "aiohttp", "websockets", "gi"}
UNIT_ALLOWED_OBSERVATORY = {"observatory.platform"}
_SKIP_DIRS = {"__pycache__", "node_modules", "venv", ".venv", "build", "dist"}


def _py_files(root: Path):
    # A skipped directory is pruned BEFORE the walk enters it (same list as filtering afterwards):
    # the full checkout holds .git, venvs and a 6 GB model venv, ~12 s of walking to discard.
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS and not d.startswith(".")]
        found.extend(Path(dirpath) / f for f in filenames
                     if f.endswith(".py") and not f.startswith("."))
    yield from sorted(found)


def _is_test_file(rel: Path) -> bool:
    return "tests" in rel.parts[:-1] or rel.name.startswith("test_") or rel.name == "conftest.py"


def _imports(tree: ast.AST):
    """``(lineno, module, names)`` for every import; ``names`` is None for ``import a.b``."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                yield node.lineno, a.name, None
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            yield node.lineno, node.module, [a.name for a in node.names]


def _unit_aliases(tree: ast.AST) -> set[str]:
    """Every name that is bound to the unit module itself: ``import attachment_store [as x]`` and
    plain re-bindings (``y = x``), so ``unit.store.root()`` cannot slip past a literal-name scan."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name == UNIT:
                    names.add(a.asname or UNIT)
    changed = True
    while changed:
        changed = False
        for node in ast.walk(tree):
            if (isinstance(node, ast.Assign) and isinstance(node.value, ast.Name)
                    and node.value.id in names):
                for t in node.targets:
                    if isinstance(t, ast.Name) and t.id not in names:
                        names.add(t.id)
                        changed = True
    return names


def _reach_in_violations(tree: ast.AST, rel: Path) -> list[str]:
    """Attribute access on the unit through ANY alias that is not a facade name, a ``getattr``
    with a constant non-facade name, and a dynamic import of a unit submodule."""
    out: list[str] = []
    aliases = _unit_aliases(tree)
    for node in ast.walk(tree):
        if (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)
                and node.value.id in aliases and node.attr not in FACADE):
            out.append(f"{rel}:{node.lineno}: {node.value.id}.{node.attr} reaches into the unit "
                       "(rule 1: facade names only)")
        elif isinstance(node, ast.Call):
            fn = node.func
            fname = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
            first = node.args[0] if node.args else None
            const = first.value if isinstance(first, ast.Constant) and isinstance(first.value, str) else None
            if (fname == "getattr" and isinstance(first, ast.Name) and first.id in aliases
                    and len(node.args) > 1 and isinstance(node.args[1], ast.Constant)
                    and node.args[1].value not in FACADE):
                out.append(f"{rel}:{node.lineno}: getattr({first.id}, {node.args[1].value!r}) "
                           "reaches into the unit (rule 1)")
            if (fname in ("import_module", "__import__") and const
                    and (const == UNIT + "." or const.startswith(UNIT + "."))):
                out.append(f"{rel}:{node.lineno}: dynamic import of {const} (rule 1)")
    return out


def find_violations(root: Path = PKG) -> list[str]:
    out: list[str] = []
    for path in _py_files(root):
        rel = path.relative_to(root)
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except SyntaxError:
            continue
        in_unit = rel.parts[0] == UNIT
        in_heads = rel.parts[0] == "heads" and not _is_test_file(rel)
        for lineno, mod, names in _imports(tree):
            top = mod.split(".")[0]
            where = f"{rel}:{lineno}"
            if in_unit:
                if top in UNIT_FORBIDDEN_TOP:
                    out.append(f"{where}: the unit imports {mod} (rule 2: no web / Station / GTK)")
                elif top == "observatory" and not any(
                        mod == ok or mod.startswith(ok + ".") for ok in UNIT_ALLOWED_OBSERVATORY):
                    out.append(f"{where}: the unit imports {mod} (rule 2: only observatory.platform)")
                continue
            if top != UNIT:
                continue
            if in_heads:
                out.append(f"{where}: heads/ imports {mod} (rule 3: the Station talks HTTP only)")
                continue
            if _is_test_file(rel):
                continue                      # the unit's own tests may reach into it
            if mod != UNIT:
                out.append(f"{where}: imports {mod} (rule 1: only the facade — "
                           f"`from {UNIT} import <name>`)")
            elif names is None:
                pass                          # bare `import attachment_store`: attributes below
            else:
                for n in names:
                    if n not in FACADE:
                        out.append(f"{where}: `from {UNIT} import {n}` is not a facade name "
                                   "(rule 1)")
        if not in_unit and not _is_test_file(rel):
            out.extend(_reach_in_violations(tree, rel))
    return out


def test_no_module_reaches_into_the_screenshot_unit():
    bad = find_violations()
    assert not bad, "import-boundary violations:\n  " + "\n  ".join(bad)


def test_the_facade_is_exactly_what_the_unit_exports():
    import attachment_store
    assert set(attachment_store.__all__) == FACADE
    for name in FACADE:
        assert hasattr(attachment_store, name), name


def test_ui_files_and_the_station_do_not_import_the_unit():
    # rule 3 also covers the Station's non-test files by name, so a rename cannot hide one
    for p in (PKG / "heads").glob("*.py"):
        assert UNIT not in p.read_text(encoding="utf-8").replace(
            "attachment_store.py", ""), f"{p.name} mentions {UNIT}"


@pytest.mark.parametrize("rel, source, needle", [
    ("api/x.py", "from attachment_store import store\n", "x.py:1"),
    ("api/x.py", "import attachment_store.adapters\n", "x.py:1"),
    ("api/x.py", "import attachment_store\nattachment_store.store.root()\n", "x.py:2"),
    ("api/x.py", "import attachment_store as unit\nunit.store.root()\n", "x.py:2"),
    ("api/x.py", "import attachment_store as unit\nu2 = unit\nu2.adapters.table()\n", "x.py:3"),
    ("api/x.py", "import attachment_store\ngetattr(attachment_store, 'store')\n", "x.py:2"),
    ("api/x.py", "import importlib\nimportlib.import_module('attachment_store.store')\n", "x.py:2"),
    ("observatory/x.py", "from attachment_store.turns import prepare_turn\n", "rule 1"),
    ("heads/x.py", "from attachment_store import save\n", "rule 3"),
    ("attachment_store/x.py", "from api.attachments import pane_support\n", "rule 2"),
    ("attachment_store/x.py", "from fastapi import Request\n", "rule 2"),
    ("attachment_store/x.py", "from observatory import ptyd_client\n", "rule 2"),
])
def test_the_check_fails_on_a_planted_violation(tmp_path, rel, source, needle):
    target = tmp_path / rel
    target.parent.mkdir(parents=True)
    target.write_text(source, encoding="utf-8")
    found = find_violations(tmp_path)
    assert found and any(needle in v for v in found), found


def test_the_check_allows_the_facade_and_the_unit_s_own_tests(tmp_path):
    ok = tmp_path / "api" / "ok.py"
    ok.parent.mkdir(parents=True)
    ok.write_text("import attachment_store\nimport attachment_store as unit\n"
                  "from attachment_store import save, AttachmentError\n"
                  "attachment_store.summary()\nunit.clear_sent()\n", encoding="utf-8")
    t = tmp_path / "tests" / "test_x.py"
    t.parent.mkdir()
    t.write_text("from attachment_store import store\n", encoding="utf-8")
    unit = tmp_path / "attachment_store" / "y.py"
    unit.parent.mkdir()
    unit.write_text("from observatory.platform import current_os\n"
                    "from operator_settings import store\n", encoding="utf-8")
    assert find_violations(tmp_path) == []
