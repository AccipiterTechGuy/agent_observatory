"""Standing guard: NO module/script under the observatory + siblings bakes in an absolute home
path (``/home/``, ``/srv/``, ``/Users/``) or a ``Path.home() / "agent_observatory_v1"`` join.

Motivation: such a path, when the code runs from a ``.crew-worktrees/<id>/`` copy, silently targets
the LIVE main tree instead of the worktree — a wrong-target bug (a cron truncating live logs,
containment tests passing vacuously, cross-tree writes; see ``docs/architecture/HARDCODED_PATHS_AUDIT.md``). A
repo-root resolver ALREADY EXISTS — ``observatory/config.py:SUITE_ROOT`` (``Path(__file__).resolve()
.parents[2]``) and the shell ``SCRIPT_DIR``/``SUITE_ROOT`` pattern — so every path must derive from
THIS checkout's location, never a fixed absolute.

Two techniques (mirrors ``tests/test_no_agent_folder_reads.py``'s AST scan):
  * Python — AST walk: a NON-docstring string literal must not contain ``/home/`` / ``/srv/`` /
    ``/Users/``; AND no ``Path.home()`` call may be joined (via ``/``) with an
    ``"agent_observatory_v1"`` / ``"agent_observatory"`` string. The second half needs its OWN AST
    pattern — a plain substring scan can't see ``Path.home() / "agent_observatory_v1"`` (no ``/home/``
    literal appears), and that form was over HALF of the audit's CRITICAL hits.
  * Shell — a per-non-comment-line substring scan for the same three tokens.

There are no suite-root exceptions: config resolves wavefront from the current checkout too.
"""
from __future__ import annotations

import ast
import pathlib

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent.parent          # …/agent_observatory
_SUITE_ROOT = _ROOT.parent                                      # …/agent_observatory_v1

# Python package dirs scanned (relative to agent_observatory). Their own tests/ are excluded — a
# test may legitimately carry a forbidden literal as a negative-scan fixture. ``scripts/`` is
# included so the P1-fixed dev harness (chat_history_harness.py) can't silently regress.
_PY_DIRS = ("observatory", "crew", "voice", "gallery_store", "Local_AI_Chat",
            "recorder", "chat_history", "code_history", "tool_calls", "operator_settings",
            "scripts")

# Shell globs scanned (relative to the SUITE root — some live outside agent_observatory).
_SH_GLOBS = ("scripts/*.sh", "agent_observatory/scripts/*.sh", "agent_observatory/voice/*.sh",
             "agent_observatory/crew/*.sh", "video_transformation_to_text/*.sh")

_FORBIDDEN = ("/home/", "/srv/", "/Users/")
_HOME_JOIN_TOKENS = ("agent_observatory_v1", "agent_observatory")

# Shell lines allowed a forbidden substring, matched by a token appearing on the line: the
# downloaded external ASR model store (its own $VTT_NEMOTRON_DIR / --nemotron-model-dir override
# lives in nemotron.py — CONFIG bucket, genuinely external, not repo content).
_SH_ALLOWED_SUBSTR = ("models/nemotron-asr",)


def _docstring_ids(tree: ast.AST) -> set:
    """id()s of the string-Constant nodes that are docstrings (module/class/function first stmt)."""
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", None) or []
            if (body and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)):
                out.add(id(body[0].value))
    return out


def _is_home_call(node: ast.AST) -> bool:
    """True if node is a ``*.home()`` call (i.e. ``Path.home()`` / ``pathlib.Path.home()``)."""
    return (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
            and node.func.attr == "home" and not node.args and not node.keywords)


def _home_suite_joins(tree: ast.AST):
    """Yield the nodes that combine a ``Path.home()`` call with an ``agent_observatory_v1`` /
    ``agent_observatory`` string literal — via a ``/`` operator OR a ``.joinpath(...)`` call.
    Both are the identical worktree hazard and both are invisible to a plain substring scan, so
    the ``.joinpath`` form needs its own AST arm (not just the ``/``-BinOp one)."""
    seen = set()
    for node in ast.walk(tree):
        is_div = isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div)
        is_joinpath = (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                       and node.func.attr == "joinpath")
        if not (is_div or is_joinpath):
            continue
        descendants = list(ast.walk(node))
        if not any(_is_home_call(d) for d in descendants):
            continue
        if any(isinstance(d, ast.Constant) and isinstance(d.value, str)
               and d.value in _HOME_JOIN_TOKENS for d in descendants):
            key = (getattr(node, "lineno", 0), getattr(node, "col_offset", 0))
            if key not in seen:
                seen.add(key)
                yield node


def _py_files():
    files = []
    for d in _PY_DIRS:
        base = _ROOT / d
        if not base.is_dir():
            continue
        for p in base.rglob("*.py"):
            rel = p.relative_to(base)
            # Root-relative parts ONLY: matching absolute parts is the vacuous-green
            # incident class (a checkout living under a skipped name scans zero files).
            if "__pycache__" in rel.parts or "tests" in rel.parts:
                continue
            # Installed environments are third-party code, not ours to police — a venv
            # created inside a scanned dir (voice/.venv, 2026-07-12) drowned the sweep
            # in site-packages hits.
            if any(part == ".venv" or part.endswith("venv") for part in rel.parts):
                continue
            files.append(p)
    return sorted(files)


def _sh_files():
    files = []
    for glob in _SH_GLOBS:
        files.extend(_SUITE_ROOT.glob(glob))
    return sorted(set(files))


def test_scan_roots_present():
    assert (_ROOT / "observatory").is_dir(), "observatory/ missing — wrong scan root?"
    assert _py_files(), "no python files found — wrong scan root?"
    assert _sh_files(), "no shell scripts found — wrong scan root?"


def test_the_scan_walks_the_tree_it_claims():
    """Non-empty is not coverage: half the scope list could rot away and the asserts
    above would still pass. The scanned set must equal an independent recount of the
    same scope (os.walk, pruned by bare dir NAME — root-relative by construction),
    failing in BOTH directions, and every named scope root must still exist."""
    from sweep_recount import assert_sweep_matches_recount, recount_tree_files

    missing = [d for d in _PY_DIRS if not (_ROOT / d).is_dir()]
    assert not missing, f"python scan roots that no longer exist — stale scope: {missing}"
    assert_sweep_matches_recount(
        _py_files(),
        recount_tree_files([_ROOT / d for d in _PY_DIRS], suffixes=(".py",),
                           prune_dir_names={"__pycache__", "tests"},
                           prune_dir_suffixes=("venv",)),
        what="the hardcoded-home-path python scan")

    sh_roots = [_SUITE_ROOT / glob.removesuffix("*.sh").rstrip("/") for glob in _SH_GLOBS]
    missing_sh = [str(r.relative_to(_SUITE_ROOT)) for r in sh_roots if not r.is_dir()]
    assert not missing_sh, f"shell scan roots that no longer exist — stale scope: {missing_sh}"
    assert_sweep_matches_recount(
        _sh_files(),
        recount_tree_files(sh_roots, suffixes=(".sh",), recursive=False),
        what="the hardcoded-home-path shell scan")


@pytest.mark.parametrize("path", _py_files(), ids=lambda p: str(p.relative_to(_SUITE_ROOT)))
def test_py_no_hardcoded_home(path):
    src = path.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(path))
    docstrings = _docstring_ids(tree)

    # 1) no NON-docstring string literal contains an absolute home path
    for node in ast.walk(tree):
        if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                and id(node) not in docstrings):
            hit = next((tok for tok in _FORBIDDEN if tok in node.value), None)
            assert hit is None, (
                f"{path.relative_to(_SUITE_ROOT)}: non-docstring string literal contains {hit!r} "
                f"({node.value[:80]!r}) — derive from config.SUITE_ROOT / __file__ instead"
            )

    # 2) no Path.home() joined with an agent_observatory_v1/agent_observatory string literal
    joins = list(_home_suite_joins(tree))
    assert not joins, (
        f"{path.relative_to(_SUITE_ROOT)}: Path.home() joined with a suite dir at line(s) "
        f"{[n.lineno for n in joins]} — use config.SUITE_ROOT (or Path(__file__)...parents[N]) "
        f"so a worktree run does not target the main tree"
    )


@pytest.mark.parametrize("path", _sh_files(), ids=lambda p: str(p.relative_to(_SUITE_ROOT)))
def test_sh_no_hardcoded_home(path):
    for lineno, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        stripped = raw.lstrip()
        if not stripped or stripped.startswith("#"):          # blank or comment/shebang
            continue
        hit = next((tok for tok in _FORBIDDEN if tok in raw), None)
        if hit is None or any(sub in raw for sub in _SH_ALLOWED_SUBSTR):
            continue
        pytest.fail(
            f"{path.relative_to(_SUITE_ROOT)}:{lineno}: non-comment line contains {hit!r} "
            f"({raw.strip()[:80]!r}) — resolve from $SCRIPT_DIR/$SUITE_ROOT instead"
        )
