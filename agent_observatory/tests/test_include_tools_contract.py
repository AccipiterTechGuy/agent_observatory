"""`include_tools` must mean something in every parser that accepts it.

Qwen and Antigravity took the flag and ran `del include_tools`. Passing False got the right answer
for a reason the caller could not see; passing True got a WRONG answer with no signal at all. The
card required these be fixed or routed around explicitly — this is the explicit route, and it is a
declaration the parsers are held to rather than a comment.
"""
import ast
import importlib
import inspect
import pathlib
import sys
import tempfile
import textwrap

import pytest

#: Every transcript parser whose `parse()` takes `include_tools`.
PARSERS = ("qwen_transcript", "antigravity_transcript", "codex_transcript", "claude_transcript")


def _module(name):
    return importlib.import_module(f"observatory.{name}")


def _emits(name):
    """`None` when undeclared, so a missing declaration FAILS a test rather than
    erroring at collection — a collection error reports as "no tests ran", which is
    how a revert of this contract produced a green-looking run."""
    return getattr(_module(name), "EMITS_TOOL_ROWS", None)


@pytest.mark.parametrize("name", PARSERS)
def test_every_parser_DECLARES_whether_it_can_emit_tool_rows(name):
    """The declaration is the fix. Without it "no tool rows" is unattributable."""
    mod = _module(name)
    assert isinstance(getattr(mod, "EMITS_TOOL_ROWS", None), bool), (
        f"{name} accepts include_tools without declaring whether it can honour it")


@pytest.mark.parametrize("name", [n for n in PARSERS if _emits(n) is False])
def test_a_parser_that_cannot_emit_tool_rows_HONOURS_False_by_construction(name):
    """`include_tools=False` asks for no tool rows, and these produce none in either mode — so
    False is satisfied. What the declaration adds is that True is KNOWN not to be."""
    mod = _module(name)
    lines = ["> hello there", "some reply text", "> second prompt", "another reply"]
    assert mod.parse(list(lines), include_tools=False) == mod.parse(list(lines), include_tools=True)



def _body_references(func) -> int:
    """How many times the function BODY READS `include_tools` — a Load, not any mention.

    THIS CHECK HAS BEEN WRONG TWICE AND BOTH FAILURES WERE THE SAME KIND: it kept passing things
    it exists to reject.

      1. It asked whether "include_tools" appeared in ``inspect.getsource(parse)``. That string is
         in the SIGNATURE of every parser here, so the check could not fail at all.
      2. It counted every ``ast.Name`` with that id — and ``del include_tools`` IS an ast.Name, in
         Delete context. So the exact no-op idiom the card named counted as a branch, and 2 of the
         4 parsers in this tree would have passed the True half on the strength of deleting the
         parameter. The adversary written to catch (1) used ``return list(lines)`` with no del — a
         shape that occurs NOWHERE in this tree — while the shape that does occur sailed through.

    Requiring ``ast.Load`` is what "reads the flag" actually means. Deleting a name is not reading
    it, and neither is rebinding it.
    """
    tree = ast.parse(textwrap.dedent(inspect.getsource(func)))
    body = tree.body[0].body
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
        body = body[1:]                                   # drop the docstring
    return sum(1 for node in body for sub in ast.walk(node)
               if isinstance(sub, ast.Name) and sub.id == "include_tools"
               and isinstance(sub.ctx, ast.Load))


@pytest.mark.parametrize("name", [n for n in PARSERS if _emits(n) is True])
def test_a_parser_that_DOES_emit_tool_rows_actually_BRANCHES_on_the_flag(name):
    """The other half, so the declaration cannot drift into decoration. Measured on the AST with
    the docstring stripped: claude reads it 5 times, codex 3, both as `if include_tools`."""
    assert _body_references(_module(name).parse) > 0, (
        f"{name} declares EMITS_TOOL_ROWS=True but never reads the flag")


def test_the_check_REJECTS_a_parser_that_keeps_the_parameter_and_honours_nothing():
    """The adversary, inline, because a check that cannot fail is not a check — and this one could
    not, in the version that shipped. Written to a real module because `inspect.getsource` cannot
    read a function defined in an exec'd string, which is part of why the shape survived review."""
    with tempfile.TemporaryDirectory() as tmp:
        pathlib.Path(tmp, "sham_transcript.py").write_text(
            "from typing import List\n"
            "EMITS_TOOL_ROWS = True\n"
            "def parse(lines: List[str], include_tools: bool = True) -> List[str]:\n"
            '    """Keeps the parameter. Branches on it never."""\n'
            "    return list(lines)\n", encoding="utf-8")
        sys.path.insert(0, tmp)
        try:
            mod = importlib.import_module("sham_transcript")
            assert "include_tools" in inspect.getsource(mod.parse), (
                "the OLD text check passes this parser, which was the first finding")
            assert _body_references(mod.parse) == 0, "the AST check rejects it"
        finally:
            sys.path.remove(tmp)
            sys.modules.pop("sham_transcript", None)


def test_the_check_REJECTS_the_del_idiom_which_is_the_shape_THIS_TREE_ACTUALLY_HAS():
    """The second adversary, and the one that matters: `del include_tools` is the exact no-op the
    card named, it is what qwen and antigravity do, and counting bare ast.Name let it pass as a
    branch. The first adversary used `return list(lines)` with no del — a shape occurring nowhere
    in this tree — so it tested a case that could not arise while missing the one that did."""
    with tempfile.TemporaryDirectory() as tmp:
        pathlib.Path(tmp, "sham_del_transcript.py").write_text(
            "from typing import List\n"
            "EMITS_TOOL_ROWS = True\n"
            "def parse(lines: List[str], include_tools: bool = True) -> List[str]:\n"
            '    """Deletes the parameter and calls that honouring it."""\n'
            "    del include_tools\n"
            "    return list(lines)\n", encoding="utf-8")
        sys.path.insert(0, tmp)
        try:
            mod = importlib.import_module("sham_del_transcript")
            body = ast.parse(textwrap.dedent(inspect.getsource(mod.parse))).body[0].body
            names = [n for x in body for n in ast.walk(x)
                     if isinstance(n, ast.Name) and n.id == "include_tools"]
            assert names and all(isinstance(n.ctx, ast.Del) for n in names), (
                "the fixture must really be del-only or it proves nothing")
            assert _body_references(mod.parse) == 0, "a del is not a read"
        finally:
            sys.path.remove(tmp)
            sys.modules.pop("sham_del_transcript", None)



def test_the_declaration_is_not_uniform_which_is_why_it_has_to_be_declared():
    """If every parser answered the same way the constant would be noise. Two of four cannot emit
    tool rows and two can, which is exactly the difference a caller needs and could not see."""
    answers = {n: _emits(n) for n in PARSERS}
    assert set(answers.values()) == {True, False}, answers
