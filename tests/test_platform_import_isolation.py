"""Standing guard: an OS must be structurally incapable of loading another OS's code.

Train card **PLATFORM MODULE SAFETY: per-OS code folders + import isolation**
(2026-07-19, synthesis W4). Linux is the live, proven system; Windows/macOS port work
(cards W5/W7/P5) must not be able to break it even by accident. The mechanism is
structural, not a code-review hope: every package keeps its OS-specific code in per-OS
folders behind ONE dispatch point, and this AST scan makes a violation a test failure.

Precedent: the same AST-lock technique as ``agent_observatory/tests/
test_no_hardcoded_home_paths.py`` and ``test_no_agent_folder_reads.py``.

## The load matrix this enforces

| Running OS | loads                          | must NEVER load (never even import) |
|------------|--------------------------------|-------------------------------------|
| Linux      | shared + ``posix/`` + ``linux/``   | ``darwin/``, ``windows/``           |
| macOS      | shared + ``posix/`` + ``darwin/``  | ``linux/``, ``windows/``            |
| Windows    | shared + ``windows/``              | ``posix/``, ``linux/``, ``darwin/`` |

## The three rules scanned (the card's enforcement §1 a/b/c)

(a) **No OS-only stdlib at module scope in shared code.** A module OUTSIDE a
    ``platform/`` folder must not import ``fcntl``/``termios``/``pty``/``winreg``/
    ``msvcrt``/``pywinpty`` at module scope — those are the imports that make a module
    un-importable on the wrong OS, which is precisely the failure this card removes.
(b) **No reach-in.** Code outside ``platform/`` must not import ``platform.<os>.*``
    directly; it must go through the dispatch in ``platform/__init__.py``. A direct
    import re-creates the load-the-wrong-OS hazard the folders exist to prevent.
(c) **No cross-OS imports.** ``platform/posix/`` may not import ``platform/windows/``
    and so on — otherwise loading the right folder transitively loads the wrong one.

Plus a structural check that every OS folder ships a README (rule 4 of the card: a
future W5/W7/P5 contributor must find a correct home documented on day one).

## What is deliberately NOT scanned

* ``tests/`` directories. A test may legitimately import ``fcntl``/``pty`` to PROVE a
  real syscall behaviour (``pty_terminal/tests/test_write_drain.py`` does), and tests
  are not shipped code — they cannot break a running Windows install.
* One-line **data** probes (``os.name == "nt"`` choosing ``Scripts/python.exe`` over
  ``bin/python``, or a per-OS argv table). The card's rule is that DATA may stay shared
  while executable OS BEHAVIOUR — process control, PTY, sensing, desktop integration —
  must live in an OS folder. A dict lookup loads no OS-specific module, so it cannot
  violate the load matrix; each surviving probe is reason-logged in the run log.
"""
from __future__ import annotations

import ast
import pathlib

import pytest

_SUITE_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _load_sweep_recount():
    """The ONE recount helper lives in ``agent_observatory/tests/sweep_recount.py`` —
    a single source, loaded by file path so this suite adds no ``sys.path`` entries
    that could shadow packages (the pattern ``live_suite_target.py`` documents for
    ``suite_control/ports.py``)."""
    import importlib.util
    path = _SUITE_ROOT / "agent_observatory" / "tests" / "sweep_recount.py"
    spec = importlib.util.spec_from_file_location("_sweep_recount_for_platform_tests", path)
    if spec is None or spec.loader is None:                 # pragma: no cover - packaging error
        raise RuntimeError(f"cannot load the recount helper from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

# Packages that own real OS-specific code and are therefore under the lock.
_SCANNED_DIRS = ("suite_control", "pty_terminal", "agent_observatory", "holo_army")
_SCANNED_FILES = ("suitectl.py",)

# stdlib/3rd-party modules that simply do not exist on the other OS. A module-scope
# import of one of these is an ImportError waiting for the wrong platform.
_OS_ONLY_MODULES = frozenset({
    "fcntl", "termios", "pty", "tty",          # POSIX
    "winreg", "msvcrt", "pywinpty", "win32api", "win32con", "win32file",  # Windows
})

_OS_FOLDERS = ("posix", "linux", "darwin", "windows")

# Directory names skipped wherever they appear.
_SKIP_DIR_NAMES = frozenset({
    "tests", "test", ".git", "__pycache__", ".venv", "venv", "node_modules",
    ".crew-worktrees", ".train-worktrees", "sandbox",
})


# AND EVERY DIRECTORY GIT IGNORES, asked of git rather than added to the name list above. On
# the operator's machine the scanned dirs also hold run data, scratch and the paid add-ons
# (`agent_observatory/space_hub/`, `agent_observatory/gamecraft_foundry/`, each its own repo).
# On 2026-11-11 a Space Hub research run downloaded YouTube's Python 2 `upload_video.py` sample
# (`except HttpError, e:`) into `space_hub/runs/.../research/R2/`. `_parsed_files` skipped it
# for not parsing, the recount still counted it, and `test_scan_actually_covers_the_codebase`
# failed on that machine only. That is not this repo's code, and no clone has the folder. The
# same rule as `test_v2_isolation.py`'s doc sweep and
# `agent_observatory/tests/test_capture_scrollback_semantics.py`. Git cannot ignore a tracked
# path, so no shipped file can leave the lock this way. Root-relative POSIX paths, as git
# reports them with cwd at the suite root: a bare-name prune would also skip a tracked
# directory that happens to share a name with an ignored one.
def _git_ignored_dirs():
    """Directories git ignores under the suite root. Git's policy, not a copy of it."""
    import os
    import subprocess

    # GIT_* stripped: a run from inside a git hook inherits GIT_DIR, which would point the
    # question at another repository or make the cwd the top of the work tree.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    out = subprocess.run(
        ["git", "ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z"],
        cwd=_SUITE_ROOT, env=env, capture_output=True, text=True, check=True).stdout
    return frozenset(entry.rstrip("/") for entry in out.split("\0") if entry.endswith("/"))


_IGNORED_DIRS = _git_ignored_dirs()


def _under_ignored_dir(rel_parts) -> bool:
    """True when any ANCESTOR of a suite-root-relative path is a directory git ignores."""
    return any("/".join(rel_parts[:i]) in _IGNORED_DIRS for i in range(1, len(rel_parts)))


def _ignored_dirs_under(name: str) -> frozenset:
    """`_IGNORED_DIRS` re-rooted at the scanned dir `name`: the recount's `prune_rel_dirs`
    compares paths relative to the root it walks, not to the suite root."""
    prefix = name + "/"
    return frozenset(d[len(prefix):] for d in _IGNORED_DIRS if d.startswith(prefix))


def _iter_python_files():
    """Every scanned .py file, as (path, relative-path-string)."""
    roots = [_SUITE_ROOT / name for name in _SCANNED_DIRS]
    for root in roots:
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*.py")):
            rel_parts = path.relative_to(_SUITE_ROOT).parts
            if any(part in _SKIP_DIR_NAMES or part.startswith(".") for part in rel_parts[:-1]):
                continue
            if _under_ignored_dir(rel_parts):
                continue
            yield path, "/".join(rel_parts)
    for name in _SCANNED_FILES:
        path = _SUITE_ROOT / name
        if path.is_file():
            yield path, name


def _platform_folder(rel: str) -> str | None:
    """The OS folder this file lives in (``"posix"``…), or ``None`` if it is shared.

    ``platform/__init__.py`` and ``platform/base.py`` are NOT in an OS folder — they are
    the dispatch and the OS-neutral bases, which every OS loads.
    """
    parts = rel.split("/")
    for index, part in enumerate(parts):
        if part == "platform" and index + 1 < len(parts) and parts[index + 1] in _OS_FOLDERS:
            return parts[index + 1]
    return None


def _in_platform_package(rel: str) -> bool:
    return "platform" in rel.split("/")[:-1] or rel.split("/")[-2:-1] == ["platform"]


# Statement types whose bodies RUN AT IMPORT TIME. An import nested in one of these
# loads its module exactly as a top-level import does — `try: import fcntl / except
# ImportError: pass` is the classic portability idiom, and it is precisely the thing this
# lock must catch, because on the wrong OS it raises ModuleNotFoundError (which an
# `except AttributeError` or a bare `except ImportError` in the wrong place will not save
# you from). Deliberately absent: FunctionDef/AsyncFunctionDef/ClassDef — their bodies
# run only when called, which IS the lazy in-branch dispatch this seam is built on.
_IMPORT_TIME_BLOCKS = tuple(
    node for node in (
        getattr(ast, name, None)
        for name in ("Try", "TryStar", "If", "With", "AsyncWith", "For", "AsyncFor", "While", "Match")
    ) if node is not None
)


def _import_time_statements(body):
    """Every statement that executes when the module is imported, at any nesting depth."""
    for node in body or []:
        yield node
        if not isinstance(node, _IMPORT_TIME_BLOCKS):
            continue
        for attr in ("body", "orelse", "finalbody"):
            yield from _import_time_statements(getattr(node, attr, None))
        for handler in getattr(node, "handlers", None) or []:
            yield from _import_time_statements(handler.body)
        for case in getattr(node, "cases", None) or []:       # match/case
            yield from _import_time_statements(case.body)


def _module_scope_imports(tree: ast.AST):
    """(module_name, lineno) for every import that runs AT IMPORT TIME.

    "Module scope" means "executes on import", not "sits at indent level zero". Imports
    inside a module-level ``try:``/``if:``/``with:``/``for:`` all run when the module is
    imported, so they are scanned too — an earlier version of this lock walked only
    ``tree.body`` and a ``try: import termios`` slipped straight through it.

    Imports inside a def/class body are still fine by design: the whole point of the
    dispatch is that a platform import happens lazily, inside the branch that selected
    it. Only an import that runs on import can load the wrong OS's code.
    """
    for node in _import_time_statements(tree.body):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name.split(".")[0], node.lineno
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                yield node.module.split(".")[0], node.lineno


def _all_import_targets(tree: ast.AST):
    """(dotted_name, lineno) for EVERY import in the file, at any scope.

    Emits BOTH the module path and each imported NAME appended to it, because
    ``from ..windows import process`` and ``from .. import windows`` reach the same
    package by different syntax — an earlier version yielded only ``node.module`` and
    the second form walked past rule (c) untouched.
    """
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name, node.lineno
        elif isinstance(node, ast.ImportFrom):
            # Relative imports keep their leading dots so "from .windows.process import X"
            # inside platform/posix/ is visible as a cross-OS reach.
            prefix = "." * node.level
            base = prefix + (node.module or "")
            yield base, node.lineno
            for alias in node.names:
                if alias.name == "*":
                    continue
                yield (f"{base}.{alias.name}" if node.module else prefix + alias.name), node.lineno


def _parsed_files():
    out = []
    for path, rel in _iter_python_files():
        try:
            out.append((rel, ast.parse(path.read_text(encoding="utf-8", errors="replace"))))
        except SyntaxError:
            continue          # not our lock's business (e.g. a py2 vendored file)
    return out


_FILES = _parsed_files()


def test_scan_actually_covers_the_codebase():
    """Guard the guard: an empty/broken scan must not pass vacuously.

    The floor is DERIVED, not typed: an independent recount of the same scope (os.walk
    pruned by bare dir NAME — root-relative by construction, sharing no code with the
    scan) must reproduce the scanned file set exactly, failing in BOTH directions —
    too few AND implausibly many. The typed ``> 100`` this replaces could only rot:
    green whether the tree outgrew it or the scan quietly under-counted it."""
    rels = {rel for rel, _ in _FILES}
    for expected in ("suite_control/process.py",
                     "pty_terminal/ptyd/session.py",
                     "agent_observatory/crew/manifest.py",
                     "agent_observatory/observatory/transcript.py"):
        assert expected in rels, f"{expected} missing from the scan"
    sr = _load_sweep_recount()
    # One recount per scanned dir, because the ignored-dir policy is passed as paths relative
    # to the walked root. Pooling the roots would let an ignored `runs` under one prune a
    # tracked `runs` under another.
    recounted = set()
    for name in _SCANNED_DIRS:
        recounted |= sr.recount_tree_files(
            [_SUITE_ROOT / name], suffixes=(".py",),
            prune_dir_names=_SKIP_DIR_NAMES, prune_dir_prefixes=(".",),
            prune_rel_dirs=_ignored_dirs_under(name))
    recounted |= {(_SUITE_ROOT / name).resolve() for name in _SCANNED_FILES
                  if (_SUITE_ROOT / name).is_file()}
    sr.assert_sweep_matches_recount(
        [(_SUITE_ROOT / rel) for rel in rels], recounted,
        what="the platform-import-isolation scan")


def test_no_os_only_imports_at_module_scope_in_shared_code():
    """Rule (a): only ``platform/<os>/`` modules may import OS-only stdlib up top."""
    violations = []
    for rel, tree in _FILES:
        if _platform_folder(rel) is not None:
            continue          # inside an OS folder — this is exactly where they belong
        for module, lineno in _module_scope_imports(tree):
            if module in _OS_ONLY_MODULES:
                violations.append(f"{rel}:{lineno} imports {module!r} at module scope")
    assert not violations, (
        "OS-only module imported at module scope outside a platform/<os>/ folder — this "
        "module cannot be imported on the other OS.\nMove the code into the package's "
        "platform/<os>/ folder and reach it through platform/__init__.py:\n  "
        + "\n  ".join(violations)
    )


def test_nothing_outside_platform_reaches_into_an_os_folder():
    """Rule (b): the dispatch in ``platform/__init__.py`` is the only door in."""
    violations = []
    for rel, tree in _FILES:
        if _in_platform_package(rel):
            continue
        for dotted, lineno in _all_import_targets(tree):
            parts = dotted.lstrip(".").split(".")
            for index, part in enumerate(parts):
                if part == "platform" and index + 1 < len(parts) and parts[index + 1] in _OS_FOLDERS:
                    violations.append(f"{rel}:{lineno} imports {dotted!r}")
    assert not violations, (
        "code outside platform/ imports an OS folder directly — that loads OS-specific "
        "code without the dispatch deciding it is the right OS.\nCall the capability "
        "factory in platform/__init__.py instead:\n  " + "\n  ".join(violations)
    )


def test_os_folders_never_import_each_other():
    """Rule (c): loading the right folder must not transitively load the wrong one."""
    violations = []
    for rel, tree in _FILES:
        mine = _platform_folder(rel)
        if mine is None:
            continue
        for dotted, lineno in _all_import_targets(tree):
            parts = dotted.lstrip(".").split(".")
            for index, part in enumerate(parts):
                candidates = []
                if part == "platform" and index + 1 < len(parts):
                    candidates.append(parts[index + 1])
                if index == 0 and dotted.startswith(".."):
                    candidates.append(part)   # "from ..windows.process import X"
                for other in candidates:
                    if other in _OS_FOLDERS and other != mine:
                        violations.append(f"{rel}:{lineno} ({mine}/) imports {dotted!r}")
    assert not violations, (
        "one OS folder imports another — the load matrix is broken.\nShared helpers "
        "belong in the platform/ package root (base.py), never in an OS folder:\n  "
        + "\n  ".join(violations)
    )


def _platform_packages():
    found = []
    for name in _SCANNED_DIRS:
        root = _SUITE_ROOT / name
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("platform/__init__.py")):
            rel_parts = path.relative_to(_SUITE_ROOT).parts
            if any(part in _SKIP_DIR_NAMES for part in rel_parts) or _under_ignored_dir(rel_parts):
                continue
            found.append(path.parent)
    return found


def test_every_platform_package_has_all_four_os_folders_with_readmes():
    """Rule 4: an empty darwin/ or windows/ still ships the rules that govern it.

    A future W5/W7/P5 contributor must find a correct, documented home on day one —
    that is what stops the next port from scattering ``if windows:`` through shared code.
    """
    packages = _platform_packages()
    assert packages, "no platform/ dispatch packages found — the seam is missing"
    missing = []
    for package in packages:
        rel_pkg = package.relative_to(_SUITE_ROOT)
        for folder in _OS_FOLDERS:
            target = package / folder
            if not target.is_dir():
                missing.append(f"{rel_pkg}/{folder}/ does not exist")
                continue
            if not (target / "README.md").is_file():
                missing.append(f"{rel_pkg}/{folder}/README.md is missing")
            if not (target / "__init__.py").is_file():
                missing.append(f"{rel_pkg}/{folder}/__init__.py is missing")
    assert not missing, "incomplete platform seam:\n  " + "\n  ".join(missing)


def test_the_platform_package_walk_covers_the_tree():
    """``assert packages`` above proves the walk found SOME dispatch point; equality
    with an independent recount (os.walk, root-relative by construction) proves it
    found them ALL and only them — failing in BOTH directions."""
    sr = _load_sweep_recount()
    recounted = {p.parent for name in _SCANNED_DIRS for p in sr.recount_tree_files(
        [_SUITE_ROOT / name], suffixes=(".py",),
        prune_dir_names=_SKIP_DIR_NAMES, prune_rel_dirs=_ignored_dirs_under(name))
        if p.name == "__init__.py" and p.parent.name == "platform"}
    sr.assert_sweep_matches_recount(_platform_packages(), recounted,
                                    what="the platform-dispatch package walk")


@pytest.mark.parametrize("package", ["suite_control", "pty_terminal/ptyd",
                                     "agent_observatory/observatory"])
def test_the_named_packages_have_a_dispatch_point(package):
    """The three packages this card restructured must each own exactly one dispatch."""
    init = _SUITE_ROOT / package / "platform" / "__init__.py"
    assert init.is_file(), f"{package}/platform/__init__.py (the dispatch point) is missing"
    tree = ast.parse(init.read_text(encoding="utf-8"))
    factories = [n.name for n in tree.body
                 if isinstance(n, ast.FunctionDef) and n.name.startswith("make_")]
    assert factories, f"{package}/platform/__init__.py defines no make_* capability factory"


# --- the inventory this card restructured must STAY restructured -------------
#
# Rules (a)-(c) above catch a forbidden IMPORT. They cannot catch a /proc path or an
# os.fork creeping back into a module whose whole job this card was to clean out —
# ``open("/proc/<pid>/stat")`` imports nothing. This lock names those modules
# explicitly, so a revert (or a merge that resurrects the old body) fails loudly.
#
# Verified during this card: an accidental `git checkout --` silently restored the
# pre-change transcript.py while every other test stayed green. This is that guard.

# module -> the OS primitives it must no longer perform inline.
_RESTRUCTURED = {
    "agent_observatory/observatory/transcript.py": ("/proc",),
    # Batch B of the macOS/Windows port: the process-sensing callers that still read /proc
    # inline and so saw every pane as dead off Linux.
    "agent_observatory/conveyor_engine/sensing.py": ("/proc", "SC_CLK_TCK", "_read_proc"),
    "agent_observatory/api/head_station.py": ("/proc", "os.kill"),
    # Windows audit (2026-11-01): the Lab's stop reached os.getpgid/killpg inline — AttributeError
    # on Windows, leaving the server on the GPU. It goes through make_process_tree now.
    "agent_observatory/llm_lab/server_ctl.py": ("/proc", "os.killpg", "os.getpgid", "SIGKILL"),
    # ...and every atomic write's rename goes through common/platform's make_file_replacer.
    "agent_observatory/common/atomic.py": ("os.replace", "sys.platform", "os.name"),
    # The head catalog's saves take the same rename (missed by the 2026-11-01 sweep).
    "agent_observatory/head_animator/heads.py": ("os.replace",),
    "agent_observatory/chat_history/adapters/_shared.py": ("/proc",),
    "agent_observatory/chat_history/adapters/antigravity.py": ("/proc",),
    "agent_observatory/chat_history/adapters/codex.py": ("/proc",),
    "agent_observatory/chat_history/adapters/grok.py": ("/proc",),
    "agent_observatory/chat_history/adapters/hermes.py": ("/proc",),
    "agent_observatory/chat_history/adapters/kimi.py": ("/proc",),
    "agent_observatory/chat_history/adapters/opencode.py": ("/proc",),
    "agent_observatory/chat_history/adapters/qwen.py": ("/proc",),
    "agent_observatory/crew/manifest.py": ("fcntl",),
    # Portable role scripts (2026-10-26): the bin/<role> dispatcher and the train's run writer
    # lock through make_file_lock, never fcntl/flock(1) inline, and pick the OS through the seam.
    "agent_observatory/conveyor_engine/runs.py": ("fcntl", "flock ", "sys.platform", "os.name"),
    "agent_observatory/common/role_cli.py": ("fcntl", "msvcrt", "flock ", "sys.platform",
                                             "os.name", "os.kill"),
    "agent_observatory/api/system.py": ("os.fork", "os.setsid", "os.closerange"),
    "agent_observatory/conveyor_engine/runlock.py": ("os.kill",),
    "suite_control/process.py": ("os.killpg", "CREATE_NEW_PROCESS_GROUP"),
    "pty_terminal/ptyd/session.py": ("pty.fork", "fcntl.", "termios.", "select.select"),
}


def _code_text(path: pathlib.Path) -> str:
    """The file's source with docstrings and comments stripped.

    Prose that merely NAMES a primitive ("the /proc readers moved to…") must not trip
    the lock — only code that performs it. Same technique as the sibling AST locks.
    """
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", None) or []
            if (body and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)):
                docstrings.add(id(body[0].value))
    keep = []
    for line in source.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        keep.append(line.split("  #")[0])
    text = "\n".join(keep)
    # Drop docstring bodies wholesale (they are multi-line; the line filter can't see them).
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and id(node) in docstrings:
            text = text.replace(str(node.value), "")
    return text


@pytest.mark.parametrize("rel,forbidden", sorted(_RESTRUCTURED.items()))
def test_restructured_modules_do_not_perform_os_primitives_inline(rel, forbidden):
    path = _SUITE_ROOT / rel
    assert path.is_file(), f"{rel} disappeared — the inventory lock is stale"
    code = _code_text(path)
    offenders = [token for token in forbidden if token in code]
    assert not offenders, (
        f"{rel} performs {offenders} inline again — train card W4 moved that into the "
        f"package's platform/<os>/ folder. Reach it through platform/__init__.py "
        f"instead of restoring the old body."
    )


# --- self-tests: lock the WALKERS' contract ---------------------------------
#
# The scans above are only as good as what the walkers can see, and twice now a real
# violation walked past them while every test stayed green:
#   * `try: import termios` at module scope — _module_scope_imports read only tree.body,
#     so anything one level down was invisible, even though a module-level try/if/with
#     body runs at IMPORT time. (`try: import fcntl / except ImportError` is the classic
#     portability idiom, so this is the shape a real regression would take.)
#   * `from .. import windows` — _all_import_targets yielded node.module and discarded
#     node.names, so the name form of a cross-OS import was never examined.
# Both were caught in review, not by the suite. These tests exist so the NEXT such hole
# fails here instead: they assert the walkers directly, on source snippets, with no file
# mutation — fast, hermetic, and specific about which shape broke.

_RUNS_AT_IMPORT = [
    ("plain",              "import fcntl"),
    ("try body",           "try:\n    import fcntl\nexcept ImportError:\n    pass"),
    ("except handler",     "try:\n    pass\nexcept Exception:\n    import fcntl"),
    ("try finally",        "try:\n    pass\nfinally:\n    import fcntl"),
    ("try else",           "try:\n    pass\nexcept Exception:\n    pass\nelse:\n    import fcntl"),
    ("if body",            "if True:\n    import fcntl"),
    ("if else",            "if x:\n    pass\nelse:\n    import fcntl"),
    ("with body",          "with open('f') as fh:\n    import fcntl"),
    ("for body",           "for i in y:\n    import fcntl"),
    ("while body",         "while x:\n    import fcntl"),
    ("try nested in if",   "if a:\n    try:\n        import fcntl\n    except Exception:\n        pass"),
    ("from-import in try", "try:\n    from termios import TIOCSWINSZ\nexcept Exception:\n    pass"),
]

_RUNS_ONLY_WHEN_CALLED = [
    ("function body",      "def f():\n    import fcntl"),
    ("method body",        "class C:\n    def m(self):\n        import fcntl"),
    ("def inside try",     "try:\n    def f():\n        import fcntl\nexcept Exception:\n    pass"),
]


@pytest.mark.parametrize("shape,source", _RUNS_AT_IMPORT, ids=[s for s, _ in _RUNS_AT_IMPORT])
def test_walker_sees_every_import_that_runs_at_import_time(shape, source):
    """An import in ANY module-level block runs on import — the walker must see it."""
    found = {name for name, _ in _module_scope_imports(ast.parse(source))}
    assert found & _OS_ONLY_MODULES, (
        f"_module_scope_imports missed an OS-only import in a module-level {shape}. "
        f"That body EXECUTES on import, so this shape is a real load-matrix break "
        f"that would pass the scan. Saw: {sorted(found)}"
    )


@pytest.mark.parametrize("shape,source", _RUNS_ONLY_WHEN_CALLED,
                         ids=[s for s, _ in _RUNS_ONLY_WHEN_CALLED])
def test_walker_ignores_lazy_imports(shape, source):
    """def/class bodies are the LAZY dispatch pattern — flagging them would break it."""
    found = {name for name, _ in _module_scope_imports(ast.parse(source))}
    assert not (found & _OS_ONLY_MODULES), (
        f"_module_scope_imports flagged a lazy import in a {shape}. Those run only when "
        f"called — that is exactly how platform/__init__.py dispatches. Saw: {sorted(found)}"
    )


@pytest.mark.parametrize("source,must_contain", [
    ("from ..windows import process",     "..windows"),
    ("from .. import windows",            "..windows"),
    ("from .platform import windows",     ".platform.windows"),
    ("from .platform.windows import p",   ".platform.windows"),
    ("import pkg.platform.darwin",        "pkg.platform.darwin"),
    ("try:\n    from .. import darwin\nexcept Exception:\n    pass", "..darwin"),
])
def test_walker_emits_the_os_folder_for_every_import_syntax(source, must_contain):
    """Same package reached by different syntax must produce the same visible target.

    ``from ..windows import process`` and ``from .. import windows`` load the identical
    package; rules (b)/(c) can only judge what the walker emits, so both must surface it.
    """
    targets = {dotted for dotted, _ in _all_import_targets(ast.parse(source))}
    assert must_contain in targets, (
        f"_all_import_targets did not surface {must_contain!r} for {source!r} — rules "
        f"(b)/(c) cannot judge an import they never see. Emitted: {sorted(targets)}"
    )
