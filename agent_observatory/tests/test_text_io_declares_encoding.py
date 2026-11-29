"""Product code names its text encoding on every text-mode open/read_text/write_text, and on
every ``subprocess`` call that decodes its output as text.

Without ``encoding=`` Python uses the locale's: UTF-8 on Linux and macOS, but cp1252 on a
stock Windows install — so a transcript with an em dash or an emoji reads as mojibake, or
raises UnicodeDecodeError, on exactly the OS nobody here runs — and ``subprocess.run(...,
text=True)`` decodes a child's output (git's, a CLI's) the same way. The macOS/Windows port
fixed the production sites; this lock keeps new ones from appearing.

Scope: the packages the observatory serves from. Excluded on purpose: ``heads/`` (the desktop
client: the GTK app is Linux-only; since 2026-11-11 ``heads/platform/darwin`` also runs on
macOS — in the Observatory process for the status API — and is NOT yet covered by this lock,
see MAC-034 in docs/macos-install/ISSUES_AND_CHANGES.md), ``crew/`` (frozen; its bwrap arena and socat helpers are
Linux-only), ``scripts/`` and ``Tool/`` (operator dev tools), ``head_animator/`` (its own venv,
suite and service — the GPU TTS tier), and ``platform/linux/`` (reads ASCII /proc files on the
one OS that has them). Binary mode is exempt.
"""
from __future__ import annotations

import ast
import pathlib

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_PACKAGES = ("api", "attachment_store", "chat_history", "code_history", "colour_reparse",
             "common", "conveyor_engine", "gallery_store", "llm_lab", "loop_engine",
             "observatory", "operator_settings", "recorder", "runtime", "tool_calls")
_TOP_MODULES = ("app.py", "closed_session_history.py", "research_store.py", "train_cli.py",
                "train_history.py", "train_store.py")
_EXCLUDED = ("observatory/platform/linux/",)
#: Receivers whose ``.open`` is not a text-file open.
#: (``io.open`` and ``codecs.open`` ARE text opens with the locale default — not listed.)
_NOT_TEXT_OPEN = {"os", "gzip", "tarfile", "zipfile", "webbrowser", "Image",
                  "sqlite3", "tempfile", "lzma", "bz2", "wave", "shelve", "dbm"}
_SUBPROCESS_CALLS = {"run", "Popen", "check_output", "call", "check_call"}


def _files():
    for pkg in _PACKAGES:
        for p in sorted((_ROOT / pkg).rglob("*.py")):
            rel = p.relative_to(_ROOT).as_posix()
            if "/tests/" in rel or p.name.startswith("test_") or rel.startswith(_EXCLUDED):
                continue
            yield rel, p
    for name in _TOP_MODULES:
        yield name, _ROOT / name


def _mode(call: ast.Call, positional: int):
    for kw in call.keywords:
        if kw.arg == "mode":
            return kw.value.value if isinstance(kw.value, ast.Constant) else "?"
    if len(call.args) > positional:
        arg = call.args[positional]
        return arg.value if isinstance(arg, ast.Constant) else "?"
    return "r"


def _offenders(tree: ast.AST):
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if any(kw.arg == "encoding" for kw in node.keywords):
            continue
        if any(kw.arg is None for kw in node.keywords):
            continue                      # **kwargs may carry it — not provable either way
        func = node.func
        if (isinstance(func, ast.Attribute) and func.attr in _SUBPROCESS_CALLS
                and isinstance(func.value, ast.Name) and func.value.id == "subprocess"):
            decodes = [kw for kw in node.keywords if kw.arg in ("text", "universal_newlines")
                       and not (isinstance(kw.value, ast.Constant) and not kw.value.value)]
            if decodes:
                yield node.lineno
            continue
        if (isinstance(func, ast.Name) and func.id == "open") or (
                isinstance(func, ast.Attribute) and func.attr == "open"
                and isinstance(func.value, ast.Name) and func.value.id in ("io", "codecs")):
            mode = _mode(node, 1)             # the builtin's signature: open(file, mode, ...)
        elif isinstance(func, ast.Attribute) and func.attr == "open":
            if isinstance(func.value, ast.Name) and func.value.id in _NOT_TEXT_OPEN:
                continue
            mode = _mode(node, 0)
        elif isinstance(func, ast.Attribute) and func.attr in ("read_text", "write_text"):
            mode = "t"
        else:
            continue
        if not isinstance(mode, str) or "b" in mode or mode == "?":
            continue
        yield node.lineno


def test_text_io_in_product_code_names_its_encoding():
    found = []
    for rel, path in _files():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        found += [f"{rel}:{line}" for line in _offenders(tree)]
    assert not found, (
        "text-mode file I/O or subprocess text=True without encoding= (cp1252 on Windows) — "
        "pass encoding=\"utf-8\":\n  "
        + "\n  ".join(found))


def test_the_lock_sees_what_it_claims():
    """The walk must actually reach the packages, and the detector must fire on the shapes."""
    assert sum(1 for _ in _files()) > 200
    src = ("open(p)\nopen(p, 'rb')\nopen(p, 'w', encoding='utf-8')\nP.read_text()\n"
           "P.write_text(s, encoding='utf-8')\nP.open('a')\nos.open(p, 1)\n"
           "subprocess.run(a, text=True)\nsubprocess.run(a, text=True, encoding='utf-8')\n"
           "subprocess.run(a)\nio.open(p)\nsubprocess.check_output(a, universal_newlines=True)\n")
    assert list(_offenders(ast.parse(src))) == [1, 4, 6, 8, 11, 12]
