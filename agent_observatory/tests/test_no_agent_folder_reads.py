"""Phase E lock: NO module under ``observatory/`` reads any AI CLI's private storage.

This is the durable guarantee of the install-independent 3-way history split: chat / code / tool
history are derived ONLY from the rendered terminal screen, never from ``~/.claude`` JSONL,
``~/.codex`` rollouts, opencode's SQLite DB, or ``~/.hermes`` state. We assert it structurally so a
future change can't silently re-introduce a storage read.

Method (AST, so comments + DOCSTRINGS may freely DISCUSS what we don't read — only real code counts):
  * no ``import sqlite3`` / ``from sqlite3 …`` anywhere under observatory/;
  * no NON-docstring string literal references an agent storage path
    (``~/.claude`` / ``.codex`` / ``.qwen`` / ``.hermes`` path segments, ``rollout-`` files,
    opencode's ``opencode.db`` / ``.local/share/opencode``).
/proc reads and read-only ``git`` queries are ALLOWED (they are not agent-folder storage).
"""
from __future__ import annotations

import ast
import pathlib

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
_OBS_DIR = _ROOT / "observatory"
# The Cli_loop_Engine sibling is held to the SAME contract: it reads pane_logs + the HTTP/action
# surface only, never an agent folder. Its own tests/ are NOT scanned (they may carry forbidden-path
# strings as negative-test fixtures).
_LOOP_DIR = _ROOT / "loop_engine"

# Tokens that, in a CODE string literal, mean the app is reaching into a CLI's private storage.
# Bare ".codex"/".qwen"/".hermes" segments are included — that's exactly how the old reader built
# paths (``Path.home() / ".codex" / "sessions"``) — and have no legitimate use in observatory/.
_FORBIDDEN_STRINGS = (
    ".claude",          # claude transcripts: ~/.claude/projects/<slug>/<uuid>.jsonl
    ".codex",           # codex rollouts:    ~/.codex/sessions/.../rollout-*.jsonl
    ".qwen",
    ".hermes",
    "rollout-",
    "opencode.db",
    ".local/share/opencode",
)

# No exceptions. The legacy workflow board (the one feature that read ~/.claude/projects) was
# retired, so the observatory now reads agent storage NOWHERE — there is nothing to exempt.
_ALLOWED: set = set()


def _docstring_nodes(tree: ast.AST) -> set:
    """ids() of the string-Constant nodes that are docstrings (module/class/function first stmt)."""
    out = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", None) or []
            if (body and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)):
                out.add(id(body[0].value))
    return out


def _py_files():
    # Root-relative parts ONLY: matching absolute parts is the vacuous-green incident
    # class (a checkout living under a skipped name scans zero files and passes).
    obs = [p for p in _OBS_DIR.rglob("*.py")
           if "__pycache__" not in p.relative_to(_OBS_DIR).parts]
    loop = [p for p in _LOOP_DIR.rglob("*.py")
            if "__pycache__" not in p.relative_to(_LOOP_DIR).parts
            and "tests" not in p.relative_to(_LOOP_DIR).parts]
    return sorted(obs + loop)


def test_observatory_files_exist():
    files = _py_files()
    assert files, "no observatory/*.py found — wrong path?"
    # the gutted transcript.py must still exist (it carries the /proc + startup helpers we kept)
    assert (_OBS_DIR / "transcript.py").exists()
    # the opencode SQLite reader must be GONE
    assert not (_OBS_DIR / "opencode_transcript.py").exists(), \
        "opencode_transcript.py (the SQLite reader) must be deleted in Phase E"


def test_the_sweep_walks_the_tree_it_claims():
    """Non-empty is not coverage: the scanned set must equal an independent recount of
    the same two scopes (os.walk, pruned by bare dir NAME — root-relative by
    construction), failing in BOTH directions."""
    from sweep_recount import assert_sweep_matches_recount, recount_tree_files

    assert_sweep_matches_recount(
        _py_files(),
        recount_tree_files([_OBS_DIR], suffixes=(".py",), prune_dir_names={"__pycache__"})
        | recount_tree_files([_LOOP_DIR], suffixes=(".py",),
                             prune_dir_names={"__pycache__", "tests"}),
        what="the agent-folder-reads sweep")


@pytest.mark.parametrize("path", _py_files(), ids=lambda p: p.name)
def test_module_has_no_agent_folder_read(path):
    src = path.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(path))
    docstrings = _docstring_nodes(tree)

    # 1) no sqlite3 import
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert all(a.name != "sqlite3" for a in node.names), f"{path.name} imports sqlite3"
        if isinstance(node, ast.ImportFrom):
            assert node.module != "sqlite3", f"{path.name} imports from sqlite3"

    # 2) no NON-docstring string literal names an agent storage path
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            low = node.value.lower()
            hit = next((tok for tok in _FORBIDDEN_STRINGS
                        if tok in low and (path.name, tok) not in _ALLOWED), None)
            assert hit is None, (
                f"{path.name}: non-docstring string literal references agent storage "
                f"({hit!r} in {node.value[:80]!r}) — Phase E independence violated"
            )
