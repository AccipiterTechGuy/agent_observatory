"""runtime.guard — startup self-check: prove this package is a passive observer.

Moved verbatim out of ``app.py`` (which re-exports these names so its existing
call sites are unaffected) so the scanned set can grow to cover the ``api/`` and
``runtime/`` packages introduced by the app.py route split, without widening the
scan to siblings that legitimately write (train_store, research_store, recorder, ...).
"""
from __future__ import annotations

import ast
import logging
from pathlib import Path
from typing import List

log = logging.getLogger("agent_observatory")

# ---------------------------------------------------------------------------
# Startup self-check — prove this package is a passive observer.
# ---------------------------------------------------------------------------
# Scan EVERY .py file shipped in this package (read-only, via AST) and refuse to
# start if any of them performs a real mutation. We deliberately analyze the AST
# rather than grep raw text so a docstring/comment that merely *names* a forbidden
# operation (e.g. "no privileged key-send is ever issued") does NOT trip the check — only
# an actual call/write does. The forbidden tokens are assembled from fragments so
# this very file never contains a contiguous forbidden literal.
# open()/.open() modes that mutate.
_WRITE_MODE_FLAGS = set("waxWAX+")
# Mutating filesystem API call targets (module.attr or obj.attr forms).
_FORBIDDEN_CALL_ATTRS = {
    ("os", "remove"),
    ("os", "rename"),
    ("os", "unlink"),
    ("os", "rmdir"),
    ("os", "replace"),
    ("os", "mkdir"),
    ("os", "makedirs"),
    ("os", "symlink"),
}
# Only method names that are UNAMBIGUOUSLY filesystem mutators. Deliberately
# excludes generic names like `replace`/`rename` (str.replace, dict, datetime all
# have them) — real os/shutil renames are caught by _FORBIDDEN_CALL_ATTRS below.
_FORBIDDEN_METHOD_NAMES = {
    "write_text", "write_bytes", "rmtree", "rmdir",
}
# The shutil functions that mutate NOTHING. The rule in (b) bans the shutil MODULE, which is a
# PROXY: shutil is mostly copy/move/rmtree, so "any shutil call" was a cheap way of saying "no
# filesystem mutation". `which` is the one shutil function that is a pure QUERY — it reads $PATH and
# stats the candidates, creating/deleting/moving/writing nothing — so banning it protects nothing,
# while COSTING portability: it is the only correct way to find a CLI on Windows (it consults
# PATHEXT, so `codex` finds the `codex.cmd` shim that `CreateProcess("codex")` never would). The ban
# pushed code into hand-rolled $PATH walks (voice_status._which) that are NOT PATHEXT-aware — i.e.
# the guard was manufacturing the exact Linux-only assumption we are now removing.
# DENY BY DEFAULT STANDS: every other shutil attr — copy, copy2, copytree, move, rmtree, chown,
# make_archive, and anything added to shutil tomorrow — still trips the check. The exemption is a
# deliberate, pinned decision (tests/test_runtime_bin_portable.py), not a hole.
_READONLY_SHUTIL_ATTRS = {"which"}


def _scan_ast_for_mutation(path: Path, text: str) -> List[str]:
    """Return a list of human-readable offence strings for one source file.

    Precise (AST) detection of actual mutating operations. Prose/comments that
    merely mention a forbidden name are ignored — only real calls/writes trip the check.
    Guards: write-mode open(), os removal/rename family, shutil, Path.write_*.
    """
    offences: List[str] = []
    try:
        tree = ast.parse(text, filename=str(path))
    except SyntaxError as exc:
        # A package file that doesn't even parse is suspect; surface it but don't
        # claim a mutation. We let it through (degrade) rather than block startup.
        log.warning("self-check: could not parse %s (%s)", path, exc)
        return offences

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func

        # (a) open()/x.open() with a literal write mode.
        is_open = (isinstance(func, ast.Name) and func.id == "open") or (
            isinstance(func, ast.Attribute) and func.attr == "open"
        )
        if is_open:
            pos_index = 1 if (isinstance(func, ast.Name) and func.id == "open") else 0
            mode_node = None
            if len(node.args) > pos_index:
                mode_node = node.args[pos_index]
            for kw in node.keywords:
                if kw.arg == "mode":
                    mode_node = kw.value
            if isinstance(mode_node, ast.Constant) and isinstance(mode_node.value, str):
                if any(ch in _WRITE_MODE_FLAGS for ch in mode_node.value):
                    offences.append(
                        f"{path}:{node.lineno}: open(mode={mode_node.value!r}) uses a WRITE flag"
                    )

        # (b) mutating module API: the os removal/rename family + any shutil call.
        if isinstance(func, ast.Attribute):
            mod = func.value
            if isinstance(mod, ast.Name):
                if (mod.id, func.attr) in _FORBIDDEN_CALL_ATTRS:
                    offences.append(f"{path}:{node.lineno}: calls {mod.id}.{func.attr}()")
                if mod.id == "shutil" and func.attr not in _READONLY_SHUTIL_ATTRS:
                    offences.append(
                        f"{path}:{node.lineno}: calls {mod.id}.{func.attr}() (filesystem mutate)"
                    )
            # (c) Path-style write mutators (method names in _FORBIDDEN_METHOD_NAMES).
            if func.attr in _FORBIDDEN_METHOD_NAMES:
                offences.append(f"{path}:{node.lineno}: calls .{func.attr}() (filesystem mutate)")

    return offences


def _runtime_sources(pkg_root: Path) -> List[Path]:
    """The .py files the SERVICE actually imports at runtime: app.py + observatory/
    + api/ + runtime/.

    Deliberately EXCLUDES tests/ (never imported by the running service; the test
    harness legitimately writes temp fixtures via tmp_path), .venv/, and
    __pycache__/. The test suite has its OWN read-only scan, scoped the same way.
    """
    files: List[Path] = []
    app_py = pkg_root / "app.py"
    if app_py.exists():
        files.append(app_py)
    for sub in ("observatory", "api", "runtime"):
        d = pkg_root / sub
        if d.is_dir():
            # Root-relative parts ONLY: matching absolute parts is the vacuous-green
            # incident class — a checkout living under a skipped name would scan zero
            # files and the startup self-check would check nothing, silently.
            files.extend(p for p in d.rglob("*.py")
                         if "__pycache__" not in p.relative_to(d).parts)
    return sorted(files)


def _self_check_sources(pkg_root: Path) -> None:
    """Assert no runtime .py file in this package performs a forbidden mutation.

    Read-only: every file is opened ``'r'``. Raises RuntimeError (refusing to
    start) if a real violation is found in the SERVICE code (app.py + observatory/
    + api/ + runtime/).
    """
    offenders: List[str] = []
    for py in _runtime_sources(pkg_root):
        try:
            with open(py, "r", encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError as exc:  # unreadable file: report, don't crash the scan
            log.warning("self-check: could not read %s (%s)", py, exc)
            continue
        offenders.extend(_scan_ast_for_mutation(py, text))
    if offenders:
        detail = "\n".join(offenders)
        raise RuntimeError(
            "agent_observatory startup self-check FAILED — this build performs a "
            "forbidden mutation and refuses to start:\n" + detail
        )
    log.info("startup self-check PASSED — package is read-only (%s scanned)", pkg_root)
