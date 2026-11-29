"""Every third-party module the observatory imports must be declared in requirements.txt.

Written after `pyte` shipped undeclared: `observatory/scrollback_recon.py` imports it in
four places, but the pin lived only in `pty_terminal/requirements.txt` — and the observatory
deliberately does not import the ptyd package, so it could not inherit it. The symptom was
quiet: scrollback reconstruction catches the ImportError and degrades to the strip fallback,
so a fresh install got GARBLED SCROLLBACK, not a crash. Nothing failed loudly enough to
notice until the test lane ran on a machine without it.

Scope is the packages a running observatory needs, checked by AST so a new undeclared import
fails here rather than in an operator's terminal.
"""
import ast
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
#: The packages a running observatory imports from. `tests/` is intentionally excluded —
#: test-only tools (pytest, pytest-xdist) are not runtime deps and are not pinned here.
SCANNED = ("observatory", "runtime", "api", "chat_history", "code_history", "tool_calls")

#: Import name -> distribution name, where they differ.
_DIST_NAMES = {"yaml": "pyyaml", "PIL": "pillow", "dotenv": "python-dotenv"}


def _declared() -> set[str]:
    names = set()
    for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines():
        line = line.split("#")[0].strip()
        if not line:
            continue
        # fastapi==0.136.3 · uvicorn[standard]==0.49.0 · psutil>=5.9.8,<8
        m = re.match(r"^([A-Za-z0-9_.\-]+)", line)
        if m:
            names.add(m.group(1).lower())
    return names


def _local_modules() -> set[str]:
    """Repo-local top-level names, which are never requirements.

    Counts *namespace* packages (a directory of .py files with no __init__.py) too —
    `Local_AI_Chat` and `head_animator` are imported that way — and the suite-root
    siblings like `suite_control`, which the observatory imports across the repo.
    """
    local = set()
    for path in list(ROOT.iterdir()) + list(ROOT.parent.iterdir()):
        if path.is_dir() and (any(path.glob("*.py")) or (path / "__init__.py").exists()):
            local.add(path.name)
        elif path.suffix == ".py":
            local.add(path.stem)
    for pkg in SCANNED:
        local.add(pkg)
        directory = ROOT / pkg
        if directory.is_dir():
            local.update(p.stem for p in directory.glob("*.py"))
    return local


def _imported_top_level(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:            # relative import — local by definition
                continue
            if node.module:
                names.add(node.module.split(".")[0])
    return names


def _scanned_files():
    """Every .py the third-party scan walks — the scan's real list, so the recount
    guard grades the list the scan actually uses."""
    return sorted(p for pkg in SCANNED for p in (ROOT / pkg).rglob("*.py"))


def _third_party() -> dict[str, set[str]]:
    local, out = _local_modules(), {}
    for path in _scanned_files():
        for name in _imported_top_level(path):
            if name in sys.stdlib_module_names or name in local:
                continue
            out.setdefault(name, set()).add(str(path.relative_to(ROOT)))
    return out


def test_the_dependency_scan_walks_the_tree_it_claims():
    """The pyte pin guards ONE name by hand; everything else rested on the scan being
    non-vacuous, which nothing asserted. The scanned set must equal an independent
    recount of the same scope (os.walk — root-relative by construction), failing in
    BOTH directions, and every scanned package root must still exist."""
    from sweep_recount import assert_sweep_matches_recount, recount_tree_files

    missing = [pkg for pkg in SCANNED if not (ROOT / pkg).is_dir()]
    assert not missing, f"scanned packages that no longer exist — stale scope: {missing}"
    assert_sweep_matches_recount(
        _scanned_files(),
        recount_tree_files([ROOT / pkg for pkg in SCANNED], suffixes=(".py",)),
        what="the third-party-dependency scan")


def test_every_third_party_import_is_pinned():
    declared, missing = _declared(), []
    for name, users in sorted(_third_party().items()):
        dist = _DIST_NAMES.get(name, name).lower()
        if dist not in declared and dist.replace("_", "-") not in declared:
            missing.append(f"{name} (as {dist}) imported by {', '.join(sorted(users))}")
    assert not missing, (
        "undeclared runtime dependencies — add a pin to agent_observatory/"
        "requirements.txt:\n  " + "\n  ".join(missing))


def test_pyte_specifically_is_declared_and_importable():
    """The one that actually shipped broken, pinned by name so no future tidy-up of the
    scan above can quietly drop it."""
    assert "pyte" in _declared(), "pyte is a hard requirement of scrollback_recon.py"
    pytest.importorskip("pyte", reason="declared but not installed in this environment")
