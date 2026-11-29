"""``holo_terminal.capture``'s ``scrollback`` argument — what it selects, and what it does not.

WHY THIS FILE EXISTS. ``config.LIVE_PANE_SCROLLBACK = 400`` carried the comment
``# -S -<this> history window backing that capture``. That was true under the pre-ptyd backend and has outlived
it: under ptyd, ``capture`` reads ``scrollback`` in exactly one place —

    render = "strip" if scrollback is not None else "screen"

— and never looks at the value again. Only ``lines=`` trims. So ``scrollback=1`` (antigravity)
and ``scrollback=400`` (qwen/hermes/kimi) are the SAME CALL, and the magnitude is inert.

The prose cost a real measurement. An offline stub was built to the comment rather than to the
code, tail-capping its answer at N rows, and the numbers it produced were wrong in both
directions at once: at N=1 it invented an entire CLI's worth of failures that do not exist, and
at N=400 it overstated another's by a factor of six. The correction came from an audit reading
the function, which is what these tests do instead of the next reader having to.

Four properties, and the first is the one everything else hangs on.
"""
from __future__ import annotations

import pytest

from observatory import holo_terminal


@pytest.fixture
def transport(monkeypatch):
    """Record what render each call asks ptyd for, and answer with a known multi-line ring."""
    seen = []
    ring = "\n".join(f"row {i}" for i in range(120))

    def _snapshot(sid, *, timeout=None, render="raw"):
        seen.append(render)
        return ring if render == "strip" else "row 0\nrow 1"

    monkeypatch.setattr(holo_terminal.ptyd_client, "snapshot", _snapshot)
    monkeypatch.setattr(holo_terminal, "_STRIP_TTL_S", 0)   # no memo between the calls below
    return seen, ring


def test_scrollback_1_and_scrollback_400_are_the_same_call(transport):
    """THE PROPERTY THE COMMENT DENIED. Any faithful stand-in for this function must treat
    antigravity's ``scrollback=1`` exactly like qwen's ``scrollback=400`` — an offline harness
    that gives the first one row and the second four hundred is modelling a pre-ptyd flag that is not
    there any more."""
    seen, ring = transport
    assert holo_terminal.capture("s", scrollback=1) == holo_terminal.capture("s", scrollback=400)
    assert holo_terminal.capture("s", scrollback=1) == ring, "the value truncated the answer"
    assert seen == ["strip"] * 3, seen   # two for the equality, one for the ring


@pytest.mark.parametrize("value", [1, 5, 200, 400, 10_000, 0])
def test_every_scrollback_value_including_zero_selects_the_strip_render(transport, value):
    """Zero included, deliberately: ``0`` is falsy and ``is not None`` is the real test. A stub
    written as ``if kw.get("scrollback"):`` would silently answer the visible screen for it."""
    seen, ring = transport
    assert holo_terminal.capture("s", scrollback=value) == ring
    assert seen == ["strip"]


def test_omitting_scrollback_is_the_visible_screen(transport):
    """The other half — otherwise the first test is satisfied by a function that always strips."""
    seen, _ring = transport
    assert holo_terminal.capture("s") == "row 0\nrow 1"
    assert seen == ["screen"]


def test_lines_is_what_trims_and_it_is_independent_of_scrollback(transport):
    """``lines`` is the row budget the comment attributed to ``scrollback``. Naming which argument
    does the trimming is the whole correction."""
    _seen, ring = transport
    assert holo_terminal.capture("s", scrollback=400, lines=3) == "row 117\nrow 118\nrow 119"
    assert holo_terminal.capture("s", scrollback=1, lines=3) == "row 117\nrow 118\nrow 119", (
        "the trim followed the scrollback value — it must follow `lines` alone")
    assert len(holo_terminal.capture("s", scrollback=400).splitlines()) == len(ring.splitlines())


def test_the_constant_is_documented_as_inert():
    """A magnitude that reads as a row count is a trap whatever the code does, so the comment has
    to say so. This fails if somebody restores the pre-ptyd phrasing."""
    import inspect

    from observatory import config
    src = inspect.getsource(config)
    line = next(ln for ln in src.splitlines() if ln.startswith("LIVE_PANE_SCROLLBACK"))
    assert "inert" in line.lower(), f"{line!r} does not say the number is not a row count"
    # The DEFINITION line, not the surrounding prose: the comment above it quotes the old pre-ptyd
    # phrasing on purpose, to say what it was and why it was wrong. A naive search for the phrase
    # anywhere near the constant matched that explanation — this test's first version did, which
    # is the same class of mistake as the stub it exists to prevent: grading the words instead of
    # the thing.
    assert "-S -" not in line, f"the pre-ptyd row-window claim is back on the constant: {line!r}"


def _mentions_name(node, name: str) -> bool:
    """Does this expression refer to `name`, by identifier or by string key?"""
    import ast

    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and sub.id == name:
            return True
        if isinstance(sub, ast.Constant) and sub.value == name:
            return True
    return False


def _mentions_scrollback(node) -> bool:
    """Does this expression refer to `scrollback` at all — by name or by key?"""
    return _mentions_name(node, "scrollback")   # kw.get("scrollback"), kw["scrollback"], the name


def _is_capture_standin(fn) -> bool:
    """Is this function standing in for ``holo_terminal.capture``?

    NOT "does it have a parameter named scrollback", which is what the first version asked. Both
    of the rig's own capture models are written ``def _capture_model(cur, **kw)`` — and so is
    every real call site, `capture(addr, scrollback=...)` — so the selector skipped the two
    functions the wiring record's numbers come from and the two anybody wiring the scrollback
    will edit. The generalisation "the budget's NAME is not the property" was right and had not
    reached the selector: it was still a literal-name match, one level over.

    A KNOWN LIMIT, named rather than implied: a helper called BY a stand-in — ``def _cap(rows, n):
    return rows[-n:]`` — is invisible here. Covering it needs call-graph analysis, which is more
    machinery than the defect has earned; what it would cost is a real tail-trim reached through
    one hop.
    """
    import ast

    args = fn.args
    named = {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)}
    if "scrollback" in named:
        return True
    if args.kwarg is None:
        return False
    if _mentions_scrollback(fn):
        return True
    # AND THE DOCSTRING, which is the signal `_capture_model` carries and the reason the previous
    # rule still skipped it: its body is `return cur["screen"]` and never says the word, while its
    # docstring opens "BLIND to ``scrollback``". `_mentions_scrollback` compares
    # Constant.value == "scrollback" and a docstring is ONE Constant holding the whole string, so
    # it matched nothing. A `**kw` function that talks about scrollback is a stand-in whether or
    # not the current body happens to read it — and the one that does not read it is exactly the
    # one an edit would make read it.
    return "scrollback" in (ast.get_docstring(fn) or "").lower()


def _truth_tests(fn):
    """Every expression this function branches on, unwrapped through `not` and `and`/`or`."""
    import ast

    out = []
    for node in ast.walk(fn):
        if isinstance(node, (ast.If, ast.While, ast.IfExp, ast.Assert)):
            out.append(node.test)
    seen, flat = set(), []
    while out:
        node = out.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        if isinstance(node, ast.BoolOp):
            out.extend(node.values)
            continue
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            out.append(node.operand)
            continue
        flat.append(node)
    return flat


def _lines_budget_exprs(fn):
    """Every expression in `fn` that IS the row budget — the `lines` argument and anything derived
    from it.

    BOUND-BASED, and the previous rule was location-based: it exempted every node inside the body
    of an `if` whose test mentioned `lines`. So a scrollback trim went invisible the moment it sat
    under one, INCLUDING the historical `rows[-ring_cap:]` this whole sweep was written for. An
    audit planted both under a `lines` test and got zero offenders; unguarded, both are caught.
    The difference was purely where the line sat.

    Three sources:
      * ``lines`` itself.
      * anything ASSIGNED from it: `n = int(lines)`, which is how BOTH `capture` and `api_pane`
        spell it — the audit that proposed this rule predicted the assignment trace would cover
        `api_pane` and it does. An earlier version of this docstring said the opposite ("computes
        `n` from `config.PANE_VIEW_LINES`, never from a name called `lines`"); that is the
        FALLBACK branch, and stating it as the mechanism was a claim about production nobody had
        checked, which is the class of error this whole file exists to catch.
      * whatever is passed AS ``lines=``. NOT load-bearing on any file in the tree today — it
        covers a stand-in that receives the budget under another name and hands it on, which the
        planted `one_step_removed` case is. Kept because that is a shape a wiring stub can have,
        and named as belt-and-braces rather than as coverage of a real site.

    AND NOTHING SCROLLBACK-DERIVED IS EVER A BUDGET, which closes the hole the same audit named in
    passing: `capture(addr, lines=scrollback)` would otherwise put `scrollback` into the set and
    exempt `[-scrollback:]`. A scrollback-derived value is not the row budget by definition — that
    is the property this whole file is about.

    The fixed point is bounded rather than `while True`. It converges in at most one pass per
    name, and if it ever did not, the failure direction is UNDER-exempting: more false positives,
    never a missed trim.
    """
    import ast

    exprs = {"lines"}
    for call in ast.walk(fn):
        if not isinstance(call, ast.Call):
            continue
        for kw in call.keywords:
            if kw.arg == "lines" and not _mentions_scrollback(kw.value):
                exprs.add(ast.unparse(kw.value))

    # POISONED FIRST, AND APPLIED INSIDE THE LOOP. A name that is EVER assigned — or aug-assigned
    # — from something scrollback-derived is never a row budget, whatever order the statements
    # appear in. The previous version only refused to ADD such a name, so `n = int(lines)` put
    # `n` in the set and a later `n = scrollback` could not take it out: the set was append-only
    # and the principle ("a scrollback-derived value is not the row budget BY DEFINITION") was
    # defeated by ordering rather than by spelling. AugAssign was not looked at at all, so
    # `n += scrollback` was invisible from both directions.
    #
    # Subtracting at the END is not enough, and an audit measured that too: in `x = lines;
    # x = scrollback; n = int(x)` the name `n` is derived from `x` before the poison is removed,
    # so it survives as a budget. The poison has to be known before the first pass.
    poisoned = set()
    for node in ast.walk(fn):
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            targets, value = [node.target], node.value
        else:
            continue
        if value is None or not _mentions_scrollback(value):
            continue
        for t in targets:
            if isinstance(t, ast.Name):
                poisoned.add(t.id)
    exprs -= poisoned

    for _ in range(16):
        idents = {e for e in exprs if e.isidentifier()}
        grew = False
        for node in ast.walk(fn):
            if isinstance(node, ast.Assign):
                targets, value = node.targets, node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                targets, value = [node.target], node.value
            else:
                continue
            if _mentions_scrollback(value) or not any(_mentions_name(value, i) for i in idents):
                continue
            for t in targets:
                if isinstance(t, ast.Name) and t.id not in exprs and t.id not in poisoned:
                    exprs.add(t.id)
                    grew = True
        if not grew:
            break
    return exprs


def _scrollback_offenders(path):
    """Lines in `path` where a capture stand-in treats ``scrollback`` as a flag or trims by a row
    budget. Returns ``[(lineno, why)]``.

    AST, not a token grep, and the reason is the defect this replaced. The grep looked for the
    literal token ``scrollback`` after ``[-``. The line that was actually in the tree was

        return "\n".join(rows[-ring_cap:])

    inside a ``def capture(addr, scrollback=None, **kw)``. ``ring_cap`` is not ``scrollback``, so
    the pattern promised "flag OR A ROW BUDGET" and delivered only the flag. The property is not
    "the word scrollback appears in a slice"; it is "a capture stand-in tail-trims its answer at
    all", whatever the budget is called.
    """
    import ast

    src = path.read_text(encoding="utf-8")
    tree = ast.parse(src, filename=str(path))       # a syntax error is a failure, not a skip
    out = []
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not _is_capture_standin(fn):
            continue
        for test in _truth_tests(fn):
            if not _mentions_scrollback(test):
                continue
            if isinstance(test, ast.Compare) and all(
                    isinstance(op, (ast.Is, ast.IsNot)) for op in test.ops) and all(
                    isinstance(c, ast.Constant) and c.value is None for c in test.comparators):
                continue                            # `scrollback is None` — the correct test
            out.append((test.lineno, "branches on `scrollback` truthily — `0` is falsy and "
                                     "`is not None` is the real test"))
        # THE `lines=` BUDGET IS REAL AND MUST NOT BE FLAGGED. The rule was "tail-trims at all",
        # which is false about production: `capture` itself ends with
        # `tail = out.splitlines()[-n:]` under `if lines is not None:`, and the detector called
        # that "capture never trims by `scrollback`" — a message simply untrue of that line.
        #
        # The property is one word narrower: no trim by a SCROLLBACK budget. Which trims are the
        # row budget is decided by the BOUND, not by where the line sits — see
        # `_lines_budget_exprs`, and the audit that found the location rule swallowing the very
        # defect it made room for.
        budgets = _lines_budget_exprs(fn)
        for node in ast.walk(fn):
            if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Slice):
                low = node.slice.lower
                if not (isinstance(low, ast.UnaryOp) and isinstance(low.op, ast.USub)):
                    continue
                if ast.unparse(low.operand) in budgets:
                    continue
                out.append((node.lineno,
                            "tail-trims its answer by something that is not the `lines` budget — "
                            "capture never trims by `scrollback`"))
    return sorted(set(out))


# WHAT "THE PACKAGE" IS, asked of git rather than listed here. Every walk in this file starts
# at `root.rglob(...)`, and the root is a working directory, not a source tree: on the
# operator's machine it also holds the two paid add-ons (`space_hub/`, `gamecraft_foundry/`,
# each its own repository and gitignored here) and everything their runs write. On 2026-11-11 a
# Space Hub research run downloaded YouTube's Python 2 `upload_video.py` sample
# (`except HttpError, e:`) into `space_hub/runs/.../research/R2/`, and the three guards that
# `ast.parse` every file they walk failed on it. They failed on that machine ONLY: no clone and
# no worktree has the folder, so the guards had been grading operator data nobody else could see.
#
# Skipping SyntaxError would have been the wrong fix: it is the fail-open
# `test_a_file_the_sweep_cannot_parse_is_a_failure_and_not_a_pass` already retired. A hand list
# (`space_hub/runs`, `llm_lab/runs`, `loop_engine/state`, ...) is only as complete as the last
# incident: the root isolation suite's own skip list began as three names and git reported 68.
# So the rule is git's: a directory git ignores is not the package's source. Git cannot ignore a
# tracked path (`--others` lists untracked paths only), and
# `test_every_scope_walks_the_tree_it_claims` pins that every tracked file is still walked.
def _git(cwd, *args):
    """Run git in `cwd`, return stdout, fail loudly.

    GIT_* is stripped from the environment: a suite run from inside a git hook inherits
    GIT_DIR / GIT_INDEX_FILE, which would point every call here at the operator's real
    repository, the parse control's `init` and `add` included."""
    import os
    import subprocess

    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    done = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True)
    assert done.returncode == 0, (
        f"`git {' '.join(args)}` failed in {cwd}: {done.stderr.strip()}. These guards define the "
        f"package as what git does not ignore, so they need a git checkout to know what to scan")
    return done.stdout


def _git_ignored_dirs(root):
    """Directories git ignores under `root`, as root-relative POSIX paths. Git's policy, not a
    copy of it. `cwd=root` is what makes the paths root-relative."""
    out = _git(root, "ls-files", "--others", "--ignored", "--exclude-standard", "--directory",
               "-z")
    return frozenset(entry.rstrip("/") for entry in out.split("\0") if entry.endswith("/"))


def _package_source(paths, root):
    """`paths` minus everything that is not the package's own source: a `.venv` (third-party
    code), and anything under a directory git ignores (run data, scratch, the add-ons).

    ONE filter for all four walks below, so no walk can drift to its own idea of the package.
    Root-relative parts ONLY: matching absolute parts is the vacuous-green incident class (a
    checkout living under a skipped name scans zero files and passes)."""
    ignored = _git_ignored_dirs(root)
    keep = []
    for path in paths:
        parts = path.relative_to(root).parts
        if ".venv" in parts:
            continue
        if any("/".join(parts[:i]) in ignored for i in range(1, len(parts))):
            continue
        keep.append(path)
    return keep


def _package_rglob(base, pattern, root):
    """`base.rglob(pattern)` that never descends into a directory `_package_source` drops: a
    `.venv`, or a directory git ignores. The walks still pass their list through
    `_package_source`, so the policy keeps ONE address and this only decides where not to look.

    A full checkout holds ~21 GB of run data, local models and add-on repos under ignored
    directories; walking all of it and filtering afterwards cost ~6 s a walk, eight walks in
    `test_every_scope_walks_the_tree_it_claims` alone."""
    import fnmatch
    import os
    from pathlib import Path

    ignored = _git_ignored_dirs(root)
    out = []
    for dirpath, dirnames, filenames in os.walk(base):
        here = Path(dirpath)
        rel = here.relative_to(root).parts
        dirnames[:] = [d for d in dirnames
                       if d != ".venv" and "/".join((*rel, d)) not in ignored]
        out.extend(here / name for name in filenames if fnmatch.fnmatch(name, pattern))
    return out


#: The two trees a capture stand-in can live in. Named as a constant so the sweep and the test
#: that validates the sweep's scope read the SAME list — the doc half of this file had the same
#: pair (`_doc_scope_paths` vs a test that rglobbed its own) and an audit walked through it: with
#: one directory dropped from the private copy, the forbidden shape sat in the tree with a green
#: suite. Fixing that half and leaving this one is how the defect gets a second address.
#: THE WHOLE PACKAGE, which the doc half reached two commits ago and this half could not: the
#: trim rule said "no tail-trim at all", and `capture` itself ends with `out.splitlines()[-n:]`
#: under `if lines is not None`. So widening fired on production and the green rested on a
#: hand-listed scope rather than on the property — "a scope fitted to the last defect is not a
#: scope" was this thread's own conclusion and this half could not follow it. With the rule
#: narrowed to "no trim by a scrollback budget", the package sweeps clean.
_SWEEP_SCOPE = (".",)


def _sweep_scope_paths(root=None):
    """Every file the sweep walks. The guard's real list, not a reconstruction of it.

    `root` exists for the parse control alone, which runs THIS function over a planted
    checkout; the guard always passes nothing."""
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent if root is None else root
    out = []
    for entry in _SWEEP_SCOPE:
        out.extend(_package_rglob(root / entry, "*.py", root))
    return sorted(_package_source(out, root))


def _sweep_findings(root=None):
    """The sweep exactly as the guard runs it: every scoped file through `_scrollback_offenders`.

    A function, not the guard's inline loop, so the parse control executes the guard's own scope
    and scan together. A control that rebuilt the loop would prove the loop, not the guard."""
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent if root is None else root
    bad = []
    for path in _sweep_scope_paths(root):
        for lineno, why in _scrollback_offenders(path):
            bad.append(f"{path.relative_to(root)}:{lineno}: {why}")
    return bad


def test_no_stub_anywhere_treats_scrollback_as_a_truthy_flag_or_a_row_budget():
    """THE SWEEP, because one file's prose was corrected while its code kept the old model.

    A commit fixed the comment at four sites and left `if not ring or not scrollback` with a
    `rows[-ring_cap:]` under it in tests/test_multiline_ownership.py — one file over from the
    tests above, added in that same commit to forbid exactly that shape. Correcting the words and
    leaving the code is the defect this whole run keeps finding, and here it happened INSIDE the
    fix for it.

    The rule is executed over the tree rather than asserted about one file: in any function that
    takes `scrollback`, no truthy branch on it and no tail-trim of the answer.
    """
    bad = _sweep_findings()
    assert not bad, (
        "a capture stand-in treats `scrollback` as a flag or a row budget. It is neither: "
        "`capture` tests `is not None` and never reads the value, so 0 selects the ring and 400 "
        "does not trim it.\n  " + "\n  ".join(bad))


def test_the_sweep_catches_THE_LINES_THAT_WERE_ACTUALLY_IN_THE_TREE():
    """The control, and its first version was a straw man.

    It planted `rows[-scrollback:]` — a shape that has never existed here — so it could not show
    that the row-budget pattern missed `rows[-ring_cap:]`, which is what was really in the file.
    A control that plants something easier than the defect looks identical whether the checker
    works or only agrees with the plant. This plants the historical two lines verbatim.
    """
    import tempfile
    from pathlib import Path

    plant = Path(tempfile.mkdtemp()) / "planted.py"
    plant.write_text(
        "def capture(addr, scrollback=None, **kw):\n"
        "    vis = repaint(state['turns'])\n"
        "    if not ring or not scrollback:\n"
        "        return '\\n'.join(vis)\n"
        "    rows = [r for frame in state['history'] for r in frame] + vis\n"
        "    return '\\n'.join(rows[-ring_cap:])\n", encoding="utf-8")
    found = _scrollback_offenders(plant)
    why = " ".join(w for _n, w in found)
    assert any("truthily" in w or "not scrollback" in w for _n, w in found), (
        f"the falsy branch was missed: {found}")
    assert any("tail-trims" in w for _n, w in found), (
        f"THE ROW BUDGET WAS MISSED — the half that put two wrong rows in the record. "
        f"`ring_cap` is not the token `scrollback`, and the budget's NAME is not the property: "
        f"{found}")
    assert len(found) >= 2, f"one of the two historical lines walked through: {why}"


def test_a_file_the_sweep_cannot_parse_is_a_failure_and_not_a_pass():
    """It used to fail OPEN: `_code_lines` swallowed TokenError/SyntaxError and returned [], so a
    file carrying both forbidden shapes AND a syntax error swept clean. "Looks clean and measured
    nothing" is the same shape as everything else on this list."""
    import tempfile
    from pathlib import Path

    broken = Path(tempfile.mkdtemp()) / "broken.py"
    broken.write_text("def capture(addr, scrollback=None):\n    return rows[-cap:\n",
                      encoding="utf-8")
    with pytest.raises(SyntaxError):
        _scrollback_offenders(broken)


def test_a_syntax_error_in_PACKAGE_SOURCE_still_fails_and_run_data_does_not(tmp_path):
    """THE POSITIVE CONTROL FOR THE SCOPE, through the guards' own functions: `_sweep_findings`
    for the sweep, `_doc_row_count_claims(_doc_scope_paths(...))` for the docstring guard. They
    run over a planted checkout shaped like this one: a git repo with the package in a
    subdirectory, whose own `.gitignore` names `space_hub/` exactly as the real one does.

    Three halves, because each alone has a cheaper way to pass:
      1. the Python 2 download that broke the suite, at its real relative path, really does not
         parse and really is on the rglob, and both guards are clean;
      2. one broken file in the package's own source, and both guards raise SyntaxError naming
         it. Without this, "skip whatever does not parse" passes half 1, and that is the
         fail-open this file already retired;
      3. un-ignore the folder and both guards raise on the download. The exclusion is git's
         rule, not a name and not a parse failure.
    """
    import ast

    repo = tmp_path / "suite"
    pkg = repo / "agent_observatory"
    (pkg / "observatory").mkdir(parents=True)
    _git(repo, "init", "-q")
    gitignore = pkg / ".gitignore"
    gitignore.write_text("space_hub/\n", encoding="utf-8")
    source = pkg / "observatory" / "holo_terminal.py"
    source.write_text('def capture(addr, scrollback=None):\n'
                      '    """`scrollback` is a boolean: any non-None value selects the ring."""\n',
                      encoding="utf-8")
    download = (pkg / "space_hub" / "runs" / "2026-11-11_0006" / "research" / "R2"
                / "youtube--api-samples--python--upload_video.py")
    download.parent.mkdir(parents=True)
    # `print e`, not `print(e)`: Python 3.14 parses `except HttpError, e:` (PEP 758 dropped the
    # brackets around an exception list), so that line alone broke nothing there and half 1's
    # parse check failed. A Python 2 print statement is a syntax error on every Python 3, and the
    # real download has those too.
    download.write_text("try:\n    initialize_upload()\nexcept HttpError, e:\n    print e\n",
                        encoding="utf-8")
    _git(repo, "add", "-A")

    # Each guard's scope and scan, exactly as its test composes them, pointed at the plant.
    guards = {"sweep": (lambda: _sweep_scope_paths(pkg), lambda: _sweep_findings(pkg)),
              "docstring": (lambda: _doc_scope_paths(pkg),
                            lambda: _doc_row_count_claims(_doc_scope_paths(pkg)))}

    # 1. Run data is out of both scopes, and the scopes still read the package.
    with pytest.raises(SyntaxError):
        ast.parse(download.read_text(encoding="utf-8"))
    assert download in set(pkg.rglob("*.py")), "the plant is not where the walks start from"
    for what, (scope, findings) in guards.items():
        assert source in scope(), f"the {what} scope does not read the package's own source"
        assert download not in scope(), f"the {what} scope reads gitignored run data"
        assert not findings(), f"the {what} guard fires on a clean planted package"

    # 2. A syntax error in the package's own source is still a failure in both guards.
    broken = pkg / "observatory" / "loops.py"
    broken.write_text("def capture(addr, scrollback=None):\n    return rows[-cap:\n",
                      encoding="utf-8")
    _git(repo, "add", "-A")
    for what, (_scope, findings) in guards.items():
        with pytest.raises(SyntaxError) as raised:
            findings()
        assert raised.value.filename == str(broken), (
            f"the {what} guard raised on {raised.value.filename}, not the broken source file")

    # 3. Not ignored any more, so it is the package's, and it fails like any other source.
    broken.unlink()
    gitignore.unlink()
    for what, (scope, findings) in guards.items():
        assert download in scope(), f"the {what} scope still skips a folder git no longer ignores"
        with pytest.raises(SyntaxError) as raised:
            findings()
        assert raised.value.filename == str(download), (
            f"the {what} guard raised on {raised.value.filename}, not the un-ignored download")


def test_the_sweep_looks_at_kwargs_style_stand_ins_which_is_how_they_are_written():
    """THE SELECTOR'S OWN BLIND SPOT, executed. The first version only inspected functions with a
    parameter literally named `scrollback`. Both of the rig's capture models are
    `def _capture_model(cur, **kw)` — and so is every real call site — so the sweep walked over
    the two functions the wiring record's numbers come from without looking at them.

    The generalisation "the budget's NAME is not the property" was right and had not reached the
    selector: it was still a literal-name match, one level over."""
    import tempfile
    from pathlib import Path

    plant = Path(tempfile.mkdtemp()) / "kwargs_standin.py"
    plant.write_text(
        "def _capture_model(cur, **kw):\n"
        "    if not kw.get('scrollback'):\n"
        "        return cur['screen']\n"
        "    return '\\n'.join(cur['history'][-400:])\n", encoding="utf-8")
    found = _scrollback_offenders(plant)
    assert any("truthily" in w for _n, w in found), f"the **kw falsy branch was missed: {found}"
    assert any("tail-trims" in w for _n, w in found), f"the **kw tail-trim was missed: {found}"


def test_BOTH_shipped_capture_models_are_in_the_sweeps_scope():
    """Not "the sweep is green", which an out-of-scope function also satisfies — that the
    functions it most needs to watch are actually SELECTED.

    NAMED IN THE PLURAL AND ASSERTING ONE was the previous version's defect, and it was the one
    that passes: `_capture_model` stayed out of scope while a test called
    `..._modelS_are_in_the_sweeps_scope` reported green. A scope test that checks the member you
    already believe is in scope is the same as no scope test."""
    import ast
    from pathlib import Path

    rig = Path(__file__).resolve().parent.parent / "scripts" / "cli_shape_rig.py"
    # IN THE SWEPT SET, not merely selectable. Opening the rig by hand answered "would the
    # selector pick these if it saw them" — and an audit dropped `scripts/` from the sweep's own
    # inline path list, put the forbidden falsy branch into `_scrollback_capture_model`, and got
    # a green suite including this test. Both halves of the question have to be asked of the same
    # list, which is the distinction this test's own docstring draws.
    swept = _sweep_scope_paths()
    # EVERY ENTRY, not the one file the last audit happened to name. Pinning `cli_shape_rig.py`
    # covered `scripts` and left `tests` unpinned — and an audit walked through the gap exactly as
    # it had through the other one: the ORIGINAL falsy form restored to
    # `test_multiline_ownership.py`'s stub, `tests` dropped from `_SWEEP_SCOPE`, and both this
    # test and the sweep passed. The doc half already iterates its constant; this is that loop.
    root_ = Path(__file__).resolve().parent.parent
    for entry in _SWEEP_SCOPE:
        here = root_ / entry
        assert here.exists(), f"{entry} is in the sweep scope and does not exist"
        assert [q for q in swept if here in q.parents or q == here], (
            f"{entry} is in _SWEEP_SCOPE and `_sweep_scope_paths()` returns nothing under it — "
            f"a filter in the path builder is dropping it, or the entry is spelled wrong")
    # AND THE FILES THE SWEEP EXISTS FOR. Iterating the constant only grades the list against
    # itself: dropping `tests` from `_SWEEP_SCOPE` leaves every REMAINING entry perfectly
    # non-vacuous, so the loop above passes while the sweep stops walking the file whose stub
    # this was all written for. That is the same hole the doc half had, and the same fix.
    for must in (rig,                                                  # the two capture models
                 root_ / "tests" / "test_multiline_ownership.py"):     # the original falsy stub
        assert must in swept, (
            f"the sweep does not walk {must.name} at all, so nothing below is about the sweep. "
            f"_SWEEP_SCOPE is {_SWEEP_SCOPE}")
    tree = ast.parse(rig.read_text(encoding="utf-8"))
    selected = {fn.name for fn in ast.walk(tree)
                if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
                and _is_capture_standin(fn)}
    for name in ("_capture_model", "_scrollback_capture_model"):
        assert name in selected, (
            f"{name} is not in the sweep's scope — selected: {sorted(selected)}. Both models are "
            f"what the wiring record's numbers come from and what a wiring edit touches")


def test_the_sweep_has_no_unreachable_branch_of_its_own():
    """A block that reads as a check and can never run is the shape this run has now found three
    times — `redirect_stdout(buf): pass`, `assert rig is not None`, and a
    `getattr(node, "_is_truth_test", False)` here that nothing ever set. Every attribute this
    module reads off an AST node must be one that exists."""
    import ast
    from pathlib import Path

    # PARSED, not grepped. The first version regexed the source and matched the sentence above
    # quoting the retired form — a checker that cannot tell code from prose, which is the third
    # time this run that exact trap has been laid and the second time I laid it.
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    # "does any ast class actually have this attribute", not "is it in some node's _fields" —
    # asking the narrower question flagged `_fields` itself, which is a real attribute of every
    # ast class and simply not one of anybody's fields.
    classes = [c for c in vars(ast).values() if isinstance(c, type)]
    known = {"lineno", "col_offset", "end_lineno", "end_col_offset", "ctx", "parent"}
    for cls in classes:
        known.update(getattr(cls, "_fields", ()))
        known.update(n for n in dir(cls) if not n.startswith("__"))
    reads = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) \
                and node.func.id == "getattr" and len(node.args) >= 2 \
                and isinstance(node.args[1], ast.Constant) \
                and isinstance(node.args[1].value, str):
            reads.add(node.args[1].value)
    unknown = sorted(a for a in reads if a not in known)
    assert not unknown, (
        f"this module reads node attributes no ast node defines: {unknown} — the branch under "
        f"each cannot run")


#: Phrases that say the magnitude is a row count. The pre-ptyd one and its plain-English twin.
_RETIRED_SCROLLBACK_CLAIMS = ("-S -", "that many lines of history", "lines of history (",
                              "line count is advisory", "exact line count")

#: THE WHOLE PACKAGE, and it is the third scope this has had. It was `api` after an audit found
#: the published route description; then `api` + `observatory/holo_terminal.py` after the same
#: audit found the source sentence in `capture` itself; then a THIRD site turned up in
#: `chat_history/store.py` — "The 400-row scrollback ring". Six commits in a row each corrected
#: the site the last audit named and added a guard shaped like that site, so the next one was
#: always somewhere the guard did not look. A scope fitted to the last defect is not a scope.
#:
#: Docstrings only, still, and for the reason it always was: `config.py`'s comment quotes the
#: retired phrasing on purpose to say what it was. A docstring is the thing a reader opens to find
#: out, and `help()` and the OpenAPI schema publish it.
_SCROLLBACK_DOC_SCOPE = (".",)

#: A number that qualifies a row or line, close to the word scrollback. The phrase list above
#: catches wordings somebody has already written; this catches the SHAPE. "The 400-row scrollback
#: ring" matched none of the phrases.
#:
#: THE WINDOW IS MEASURED, not picked. Over every docstring in the package: at 60 characters it
#: catches two sentences that are not the defect — `transcript.py`'s real "last ~40 lines" tail
#: (a `lines=` budget, correctly described) and `test_multiline_ownership`'s docstring DENYING
#: the claim ("not a 400-row window; the number is inert"). At 40 and below the tree is clean,
#: and the defect itself is still caught at 12. 24 sits between the two by a factor of two on
#: each side.
#:
#: AND NO DIGIT FLOOR. It was `\d{2,}`, which cannot see "1-row" — and one row is THE shape here:
#: `scrollback=1` is what an offline stub modelled antigravity from. Measured over the same
#: docstrings at the shipped window, `\d{2,}` and `\d+` are both clean, so the floor bought
#: nothing and kept out the case the whole thread is about. Keeping ordinary prose like "1 line"
#: out is the WINDOW's job, and the window is measured.
_ROW_COUNT_NEAR_SCROLLBACK = r"\b\d+[-\s]?(?:row|line)"
_ROW_COUNT_WINDOW = 24


def _doc_row_count_claims(paths):
    """Every docstring in `paths` that describes `scrollback` as a row count. `[str]`, empty when
    clean.

    ONE FUNCTION, called by the guard AND by its controls, and that is the whole reason it exists
    as a function. The previous version inlined the scan in the guard and had two "positive
    controls" that RE-IMPLEMENTED it — one ran its own `re.finditer` over a hardcoded sentence,
    the other built its own AST and checked the phrase list. Both proved the pattern and the
    window were right; neither proved the guard USED them. An audit deleted the seven-line shape
    block from the guard body and restored "The 400-row scrollback ring" to the tree, and the
    whole suite stayed green.

    That is the third time this run a check has looked measured and measured nothing —
    `redirect_stdout(buf): pass`, `assert rig is not None`, and this. The file already had the
    right shape one screen up: `_scrollback_offenders` is shared by the sweep and its control,
    which is exactly why deleting its AST walk fails the control.
    """
    import ast
    import re

    bad = []
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
                                     ast.Module)):
                continue
            doc = ast.get_docstring(node) or ""
            low = doc.lower()
            if "scrollback" not in low:
                continue
            for claim in _RETIRED_SCROLLBACK_CLAIMS:
                if claim in doc:
                    bad.append(f"{path.name}:{getattr(node, 'lineno', 0)}: {claim!r}")
            # ...and the SHAPE, not only the wordings already written: a row/line count sitting
            # next to the word. "The 400-row scrollback ring" is the site this was added for.
            for m in re.finditer("scrollback", low):
                near = low[max(0, m.start() - _ROW_COUNT_WINDOW):m.end() + _ROW_COUNT_WINDOW]
                hit = re.search(_ROW_COUNT_NEAR_SCROLLBACK, near)
                if hit:
                    bad.append(f"{path.name}:{getattr(node, 'lineno', 0)}: "
                               f"{hit.group(0)!r} qualifying `scrollback`")
    return bad


def _doc_scope_paths(root=None):
    """Every file the docstring guard reads. `root` is for the parse control only."""
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent if root is None else root
    targets = []
    for entry in _SCROLLBACK_DOC_SCOPE:
        here = root / entry
        targets.extend(sorted(_package_rglob(here, "*.py", root)) if here.is_dir() else [here])
    # Only the package's own source (`_package_source` says what that is and why git decides),
    # and not this file, which quotes the retired wordings on purpose.
    return [t for t in _package_source(targets, root) if t.name != Path(__file__).name]


def test_no_docstring_in_the_package_says_scrollback_is_a_row_count():
    """THE ONE THAT IS NOT AN INTERNAL COMMENT. `api_pane`'s docstring carried

        ``scrollback`` (>0) includes that many lines of history (-S -<scrollback>)

    three lines above the comment that says the opposite — and these are FastAPI route handlers,
    so it is the operation description in the published OpenAPI schema. Then `capture`'s own
    docstring, then `_LedgerView`'s "400-row scrollback ring": each guard was fitted to the site
    the last audit named, so the next one was always outside it. The scope is the package now.

    DOCSTRINGS ONLY, and that is the point rather than a convenience: `config.py`'s corrected
    comment quotes the retired phrasing on purpose, to say what it was and why it was wrong. A
    docstring is what a reader opens and what `help()` and the schema publish.
    """
    bad = _doc_row_count_claims(_doc_scope_paths())
    assert not bad, (
        "a docstring describes `scrollback` as a row count. It is not: capture reads it only as "
        "`is not None` and returns the whole ring either way; `lines` is the budget.\n  "
        + "\n  ".join(bad))


def test_that_guard_can_actually_fire():
    """The controls call ``_doc_row_count_claims`` — the guard's own scan — over planted files.
    Re-implementing it here is what let the guard's shape block be deleted with everything green.

    Both halves are planted: the wording the phrase list knows, and the SHAPE it does not."""
    import tempfile
    from pathlib import Path

    tmp = Path(tempfile.mkdtemp())
    by_phrase = tmp / "planted_api.py"
    by_phrase.write_text(
        'def api_pane(addr, scrollback=0):\n'
        '    """Fresh capture.\n\n'
        '    ``scrollback`` (>0) includes that many lines of history (-S -<scrollback>) so the\n'
        '    LARGE Live-terminal view has scroll content.\n'
        '    """\n', encoding="utf-8")
    assert _doc_row_count_claims([by_phrase]), "the phrase half of the guard fires on nothing"

    by_shape = tmp / "planted_store.py"
    by_shape.write_text(
        'class _LedgerView:\n'
        '    """Ownership.\n\n'
        '    The 400-row scrollback ring (``config.LIVE_PANE_SCROLLBACK``) is the AMPLIFIER.\n'
        '    """\n', encoding="utf-8")
    shape_hits = _doc_row_count_claims([by_shape])
    assert shape_hits, (
        "THE SHAPE HALF FIRES ON NOTHING. This exact sentence shipped in chat_history/store.py "
        "and matches none of the phrases — deleting the shape block from the guard used to leave "
        "the suite green with it restored")
    doc = by_shape.read_text(encoding="utf-8")
    assert not any(c in doc for c in _RETIRED_SCROLLBACK_CLAIMS), (
        "the shape plant is also caught by a phrase, so it does not show the shape half is needed")

    clean = tmp / "planted_clean.py"
    clean.write_text(
        'def capture(addr, scrollback=None):\n'
        '    """`scrollback` is a boolean: any non-None value selects the whole ring."""\n',
        encoding="utf-8")
    assert not _doc_row_count_claims([clean]), "the guard fires on a correct docstring"


def test_the_single_digit_row_count_is_the_shape_that_started_this():
    """`\\d{2,}` could not see "1-row", and one row is not a hypothetical: `scrollback=1` at
    loops.py is what an offline stub modelled antigravity from, inventing that CLI's entire row in
    a measurement across two commits. The floor bought nothing — measured over the same
    docstrings, `\\d{2,}` and `\\d+` are both clean at the shipped window — so it is gone."""
    import tempfile
    from pathlib import Path

    plant = Path(tempfile.mkdtemp()) / "one_row.py"
    plant.write_text(
        'def read(addr, scrollback=1):\n'
        '    """antigravity reads a 1-row scrollback window."""\n', encoding="utf-8")
    assert _doc_row_count_claims([plant]), "a single-digit row count next to `scrollback` is missed"


def test_the_doc_scope_actually_contains_the_docstrings_it_claims_to_watch():
    """A widened scope that reaches nothing is a widened scope on paper. Every entry must exist
    AND carry at least one docstring that talks about `scrollback` — otherwise the next person
    adds a directory, the guard stays green, and nobody learns it was never looking.

    EVERYTHING BELOW READS `_doc_scope_paths()`, the list the guard itself walks. It used to
    rglob its own from the same constant, which is the relationship the two old scan controls had
    and the one the previous commit removed — factored one half of the pair and left the other. It
    was not theoretical: `_doc_scope_paths` already carries filters this test could not see, and
    an audit added one exclusion so the paths stopped reaching `chat_history/`, restored "The
    400-row scrollback ring" to `_LedgerView`, and every test here — including this one — stayed
    green. Pinning real files in a list the guard does not use is what made it LOOK covered.
    """
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    scanned = list(_doc_scope_paths())
    assert scanned, "the guard's own path list is empty — it is scanning nothing at all"

    for entry in _SCROLLBACK_DOC_SCOPE:
        here = root / entry
        assert here.exists(), f"{entry} is in the doc scope and does not exist"
        under = [p for p in scanned if p == here or here in p.parents]
        assert under, (
            f"{entry} is in the doc scope and `_doc_scope_paths()` returns nothing under it — a "
            f"filter in the path builder is dropping it")
        found = False
        for path in under:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
                                     ast.Module)) and "scrollback" in (
                        ast.get_docstring(node) or "").lower():
                    found = True
        assert found, f"{entry} is in the doc scope and has no docstring mentioning scrollback"

    # AND THE SCOPE MUST REACH THE FILES WHOSE SENTENCES THIS THREAD HAS ALREADY HAD TO CORRECT.
    # Checking only that each listed entry is non-vacuous grades the list against itself: dropping
    # `observatory/holo_terminal.py` left every remaining entry perfectly non-vacuous, and the
    # guard went back to being unable to catch the sentence it was widened for.
    for must in (root / "observatory" / "holo_terminal.py",     # `capture`, the source sentence
                 root / "chat_history" / "store.py",            # "The 400-row scrollback ring"
                 root / "api" / "pane_live.py"):                # the published route description
        assert must in scanned, (
            f"the doc scope does not reach {must.relative_to(root)} — a site whose description of "
            f"`scrollback` this thread has already had to correct once")


def test_the_function_that_DEFINES_the_argument_is_the_one_being_watched():
    """The source sentence, specifically. Four commits corrected restatements of this fact —
    config.py's comment, the rig's comment, the blocker record, test_multiline_ownership's prose,
    the published api_pane description — while `capture`'s own docstring still said the count was
    "advisory", which reads as "honoured approximately". That is the reading a tail-cap model was
    built from. The guard scanned api/ only, so it could not have caught the original."""
    import ast
    from pathlib import Path

    src = Path(__file__).resolve().parent.parent / "observatory" / "holo_terminal.py"
    fn = next(n for n in ast.walk(ast.parse(src.read_text(encoding="utf-8")))
              if isinstance(n, ast.FunctionDef) and n.name == "capture")
    doc = ast.get_docstring(fn) or ""
    assert "scrollback" in doc.lower(), "capture's docstring stopped describing the argument"
    # THROUGH THE GUARD'S OWN SCAN, not a second copy of the phrase loop. This test used to walk
    # `_RETIRED_SCROLLBACK_CLAIMS` itself, which is the same private-copy relationship the last
    # two audits found in the scan's controls and in the scope test. What is asserted BELOW is
    # this test's own property and belongs here: the guard can only say the docstring is not
    # wrong, and this says it is informative.
    assert not _doc_row_count_claims([src]), (
        "capture's own docstring describes `scrollback` as a row count — the sentence every "
        "other description in the tree is a restatement of")
    assert "boolean" in doc.lower() or "is not None" in doc, (
        "capture's docstring does not say what the argument actually is — a reader who opens the "
        "function to find out gets nothing, which is how the row-budget reading survived")


#: Every live (non-test) call that asks `capture` for history must spell the argument the same
#: way. NOT a style rule: two spellings is how the retired 1-vs-400 model stayed written in CODE
#: while six commits corrected the sentences describing it, and it is what an offline stub was
#: modelled from — antigravity got a one-row window because `loops.py` said 1.
_HISTORY_ARG = "config.LIVE_PANE_SCROLLBACK"


def _history_call_scope_paths():
    """Every file the one-spelling walk examines — the walk's real list, so the recount
    guard below grades the list the walk actually uses. The package's own source only
    (`_package_source`), and live code only: nothing under a `tests` directory. Root-relative
    parts ONLY: matching absolute parts is the vacuous-green incident class."""
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    return sorted(p for p in _package_source(_package_rglob(root, "*.py", root), root)
                  if "tests" not in p.relative_to(root).parts)


def test_every_live_call_asks_for_history_the_same_way():
    """The axis neither other guard covers: the sweep looks at capture STAND-INS under tests/ and
    scripts/, the doc guard looks at docstrings, and a production call site is neither.

    There is no behavioural difference today — `capture` ignores the value — which is exactly why
    this is a guard rather than a bug report. If `capture` ever honours the magnitude, one CLI
    silently drops to a single row while the others keep the ring; one spelling is what stops
    that.

    WHAT THIS DOES NOT COVER, because the docstring used to claim it and the assertion did not:
    somebody adding `lines=` at one of these sites. It is not asserted because `lines=` is
    LEGITIMATE at one of them — `api_pane` passes `lines=n` as the HTTP row budget, clamped at
    2,000 — so "no site passes lines" would be false today and "only these sites may" is a list
    that goes stale. One spelling makes the case much less likely to matter, and saying so is
    better than a sentence nothing executes."""
    import ast
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    spellings = {}
    for path in _history_call_scope_paths():
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except SyntaxError:                                   # not this test's business
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            for kw in node.keywords:
                if kw.arg != "scrollback":
                    continue
                spellings.setdefault(ast.unparse(kw.value), []).append(
                    f"{path.relative_to(root)}:{node.lineno}")
    assert spellings, "no live call passes `scrollback` at all — has the argument gone?"
    # AND THE WALK MUST REACH THE SITES IT IS ABOUT. This one has no shared path list because it
    # has no second consumer to drift from — but the OTHER failure mode is the same as the doc
    # and sweep halves had: a scope that quietly stops looking. Naming the two files whose call
    # sites this exists for makes a narrowed walk fail here instead of passing empty-handed.
    reached = {Path(f.split(":")[0]).name for v in spellings.values() for f in v}
    for must in ("loops.py", "pane_live.py"):
        assert must in reached, (
            f"the walk no longer reaches {must}, which is where the 1-vs-400 model lived. A "
            f"narrowed scope passes this test by finding nothing to disagree with")
    unexpected = {k: v for k, v in spellings.items()
                  if k != _HISTORY_ARG and not k.endswith("LIVE_PANE_SCROLLBACK")
                  and k not in ("sb or None", "None")}
    assert not unexpected, (
        f"live code asks for history with more than one spelling: {unexpected}. `capture` reads "
        f"`scrollback` only as `is not None`, so every magnitude here is the same call — and a "
        f"reader models the seam from whichever number they read first.")


def test_the_lines_budget_is_not_a_scrollback_trim_in_any_of_its_three_spellings():
    """THE NARROWING, executed. The rule was "tail-trims at all", and `capture` itself ends with
    `out.splitlines()[-n:]` under `if lines is not None` — so the detector called production's own
    row budget "capture never trims by `scrollback`", a sentence that is false about that line.
    The suite was green only because the scope excluded `observatory/` by hand.

    It also blocked the next step: wiring the scrollback needs a stub that models BOTH arguments,
    and the more faithful the stub, the more certainly it tripped the guard."""
    import tempfile
    from pathlib import Path

    tmp = Path(tempfile.mkdtemp())
    ok = {
        "guarded": ("def capture(addr, *, lines=None, scrollback=None):\n"
                    "    out = RING if scrollback is not None else SCREEN\n"
                    "    if lines is not None:\n"
                    "        n = int(lines)\n"
                    "        return '\\n'.join(out.splitlines()[-n:])\n"
                    "    return out\n"),
        "bound_by_name": ("def capture(addr, *, lines=None, scrollback=None):\n"
                          "    out = RING if scrollback is not None else SCREEN\n"
                          "    return '\\n'.join(out.splitlines()[-lines:])\n"),
        "one_step_removed": ("def api_pane(addr, scrollback=0, n=200):\n"
                             "    text = capture(addr, lines=n, scrollback=(scrollback or None))\n"
                             "    return text.splitlines()[-n:]\n"),
    }
    for name, src in ok.items():
        f = tmp / f"ok_{name}.py"
        f.write_text(src, encoding="utf-8")
        assert not _scrollback_offenders(f), (
            f"the `lines` budget spelled `{name}` was reported as a scrollback trim: "
            f"{_scrollback_offenders(f)}")

    # ...and the two that ARE scrollback budgets still are.
    for name, src in {
        "by_name": ("def capture(addr, scrollback=None):\n"
                    "    return '\\n'.join(RING.splitlines()[-scrollback:])\n"),
        "by_another_name": ("def capture(addr, scrollback=None, ring_cap=400):\n"
                            "    return '\\n'.join(RING.splitlines()[-ring_cap:])\n"),
    }.items():
        f = tmp / f"bad_{name}.py"
        f.write_text(src, encoding="utf-8")
        assert _scrollback_offenders(f), f"the {name} scrollback trim is no longer caught"


def test_the_real_capture_is_inside_the_sweep_and_clean():
    """Both halves of the point: the narrowing let the scope reach production, and production
    passes. Either alone proves nothing — a clean scan of a file nobody scans, or a scope that
    reaches a file the rule is wrong about."""
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    capture_py = root / "observatory" / "holo_terminal.py"
    assert capture_py in _sweep_scope_paths(), (
        "the sweep still does not walk the function it is all about — the scope is hand-listed "
        "again")
    assert not _scrollback_offenders(capture_py), (
        f"`capture` is flagged by its own guard: {_scrollback_offenders(capture_py)}")


def test_a_scrollback_trim_is_caught_WHEREVER_IT_SITS():
    """THE LOCATION HOLE, executed. The exemption used to add every node inside the body of an
    `if` whose test mentioned `lines`, so a scrollback trim went invisible the moment it sat under
    one — including `rows[-ring_cap:]`, the exact historical line this sweep was written for.
    Unguarded, both were caught; guarded, neither was. The difference was purely where the line
    sat, which is not a property of the code's behaviour at all."""
    import tempfile
    from pathlib import Path

    tmp = Path(tempfile.mkdtemp())
    for name, body in {
        "by_name": "        out = RING.splitlines()[-scrollback:]\n",
        "by_another_name": "        out = RING.splitlines()[-ring_cap:]\n",
    }.items():
        guarded = tmp / f"guarded_{name}.py"
        guarded.write_text(
            "def capture(a, *, lines=None, scrollback=None, ring_cap=400):\n"
            "    if lines is not None:\n"
            + body
            + "        return '\\n'.join(out[-lines:])\n"
            "    return RING\n", encoding="utf-8")
        found = _scrollback_offenders(guarded)
        assert found, (
            f"a scrollback trim ({name}) is invisible under a `lines` test — the exemption is "
            f"about where the line sits rather than what its bound is")
        # ...and the legitimate trim beside it, on the same line-numbers, is NOT reported.
        assert len(found) == 1, f"the `lines` trim next to it was flagged too: {found}"


def test_a_budget_that_came_from_scrollback_is_not_a_budget():
    """The hole the same audit named in passing and did not ask for: `capture(addr,
    lines=scrollback)` would put `scrollback` into the budget set and exempt `[-scrollback:]`.
    Contrived, and closed anyway — a scrollback-derived value is not the row budget BY
    DEFINITION, which is the property this file is about, so it costs nothing to say so."""
    import tempfile
    from pathlib import Path

    plant = Path(tempfile.mkdtemp()) / "laundered.py"
    plant.write_text(
        "def capture(addr, *, scrollback=None):\n"
        "    inner(addr, lines=scrollback)\n"
        "    return '\\n'.join(RING.splitlines()[-scrollback:])\n", encoding="utf-8")
    assert _scrollback_offenders(plant), (
        "`scrollback` was laundered into the row budget by being passed as `lines=`")

    laundered = Path(tempfile.mkdtemp()) / "laundered_assign.py"
    laundered.write_text(
        "def capture(addr, *, lines=None, scrollback=None):\n"
        "    n = scrollback or lines\n"
        "    return '\\n'.join(RING.splitlines()[-n:])\n", encoding="utf-8")
    assert _scrollback_offenders(laundered), (
        "a name assigned from an expression MENTIONING scrollback was treated as a row budget")


@pytest.mark.parametrize("name,body", [
    ("reassigned", "    n = int(lines)\n    n = scrollback\n"),
    ("aug_assigned", "    n = int(lines)\n    n += scrollback\n"),
    ("two_hop", "    x = lines\n    x = scrollback\n    n = int(x)\n"),
])
def test_a_budget_poisoned_LATER_stops_being_a_budget(name, body):
    """THE ORDERING HOLE. The budget set was append-only: a name entered the first time it was
    assigned from something `lines`-derived and never left, so a LATER assignment from
    `scrollback` was refused entry and did nothing about the name already inside. The principle
    written one commit earlier — "a scrollback-derived value is not the row budget BY DEFINITION"
    — held only when the laundering happened in a single statement.

    `aug_assigned` is the sharpest: `AugAssign` was not examined at all, so `n += scrollback` was
    invisible from both directions. And `two_hop` is why the poison is applied INSIDE the fixed
    point rather than subtracted after it — `n` is derived from `x` before the poison lands."""
    import tempfile
    from pathlib import Path

    plant = Path(tempfile.mkdtemp()) / f"{name}.py"
    plant.write_text(
        "def capture(addr, *, lines=None, scrollback=None):\n"
        + body
        + "    return '\\n'.join(RING.splitlines()[-n:])\n", encoding="utf-8")
    assert _scrollback_offenders(plant), (
        f"`n` is still a row budget after being {name.replace('_', ' ')} from `scrollback` — the "
        f"set is append-only and ordering defeats the rule")


# ─────────────────────────────────────────────────────────────────────────────
# THE SECOND WAY THIS SEAM ROTS: the KIND SET, not the magnitude.
#
# Everything above pins what `scrollback` MEANS. This pins WHO GETS IT, which
# went stale independently and in five places at once. `loops.py` passes it to
# FOUR kinds — antigravity, qwen, hermes, kimi — while prose across the package
# kept saying "qwen/hermes/kimi", the trio it used to be. Every one of those read
# the set off the call site, which is the same move `loops.py:300-306` records
# six commits making about the magnitude.
#
# THE UNIT IS A SENTENCE, and that is the whole design. The first version of this
# guard used a +-2 LINE WINDOW and was wrong in three ways an audit measured:
#
#   * the trigger required the three kinds on ONE line while both escapes were
#     matched across the window, so the SAME sentence split at a line break went
#     silent. Generalising the scope (py and md, docstrings and dict entries) and
#     leaving the trigger line-local is the same asymmetry one level down.
#   * the package's own evidence doc passed only because an UNRELATED bullet two
#     lines below happened to contain the word antigravity. Delete that bullet and
#     correct prose failed. The window was tuned to a coincidence.
#   * and in the other direction, any antigravity within two lines excused a
#     genuinely wrong sentence.
#
# All three are the same root cause: proximity is not meaning. A sentence has
# both properties — it spans line breaks, and it ends where the thought does — so
# the trigger and the escape now share ONE unit and an exemption has to be EARNED
# in the sentence that makes the claim, not merely be adjacent to it.
#
# THE TRIGGER IS THE CALL TOKEN, not the bare word. `chain.py`'s "qwen 34, hermes
# 30, claude 7 (at production scrollback, qwen 66 and kimi 12)" names three kinds
# beside the word scrollback and is a LEAK COUNT, not a claim about who is
# captured how. Requiring `scrollback=` or `LIVE_PANE_SCROLLBACK` — the call, which
# is what the defect is always about — separates them, and that sentence is a real
# line in this tree rather than an invented case.
_RING_TRIO = ("qwen", "hermes", "kimi")
_RING_FOURTH = "antigravity"
_RING_MEASURED = "scrollback_wiring_cost"
#: The CALL, in the two spellings the tree uses. The bare word is not enough — see above.
_RING_CALL_TOKENS = ("scrollback=", "live_pane_scrollback")
#: A sentence ends at . ! ? — and also at a blank line, a new markdown list item and a table
#: cell boundary, which are semantic breaks carrying no terminator. Without the list-item
#: break, two neighbouring bullets read as one sentence and the adjacency defect comes back.
_SENTENCE_BREAK = __import__("re").compile(r"(?<=[.!?])\s|\|")
_LIST_ITEM = __import__("re").compile(r"^[-*]\s|^\d+\.\s")


def _kind_set_units(lines):
    """``[(line, text)]`` — sentences, joined across wraps, tagged with the line the trio completes on."""
    blocks, buf = [], []

    def flush():
        if buf:
            blocks.append(list(buf))
        buf.clear()

    for i, raw in enumerate(lines, 1):
        stripped = raw.strip()
        if not stripped or _LIST_ITEM.match(stripped):
            flush()
        if not stripped:
            continue
        buf.append((i, stripped))
    flush()

    units = []
    for block in blocks:
        for piece in _SENTENCE_BREAK.split(" ".join(text for _, text in block)):
            if piece and piece.strip():
                units.append((block, piece))
    out = []
    for block, piece in units:
        low = piece.lower()
        if not all(kind in low for kind in _RING_TRIO):
            out.append((block[0][0], piece))
            continue
        # Report the line where the THIRD kind lands, not where the sentence started — a
        # six-line gap between the two is a citation the reader has to go hunting for.
        seen, line_no = set(), block[0][0]
        for ln, text in block:
            seen.update(k for k in _RING_TRIO if k in text.lower())
            if len(seen) == len(_RING_TRIO):
                line_no = ln
                break
        out.append((line_no, piece))
    return out


def _kind_set_offenders(lines):
    """Line numbers where one sentence names the trio beside the CALL and earns no exemption."""
    hits = []
    for line_no, sentence in _kind_set_units(lines):
        low = sentence.lower()
        if not all(kind in low for kind in _RING_TRIO):
            continue
        if not any(token in low for token in _RING_CALL_TOKENS):
            continue
        if _RING_FOURTH in low or _RING_MEASURED in low:
            continue
        hits.append(line_no)
    return sorted(set(hits))


def _kind_set_scope_paths():
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    targets = []
    for pattern in ("*.py", "*.md"):
        targets.extend(sorted(_package_rglob(root, pattern, root)))
    # Same exclusions as the row-count scope: anything that is not the package's own source
    # (`_package_source`: third-party code, run data, the add-ons), and this file, which quotes
    # the stale wordings on purpose in the fixtures below.
    return [t for t in _package_source(targets, root) if t.name != Path(__file__).name]


def test_every_scope_walks_the_tree_it_claims():
    """The anti-vacuity lock for ALL FOUR walks in this file, in BOTH directions.

    Three of the walks carry named anchors already (`test_BOTH_shipped_capture_models_…`,
    the doc-scope test, the loops.py/pane_live.py reach check); anchors prove a walk
    reaches SOMEWHERE. Equality with an independent recount — os.walk pruned by bare dir
    NAME, root-relative by construction, sharing no code with the walks — proves each
    walk reaches EVERYWHERE it should and nowhere it should not. The kind-set scope had
    no guard of any kind before this test.

    The recount shares git's ignored-directory list with the walks as DATA (`prune_rel_dirs`),
    the way the root isolation suite does, so equality proves each walk applies that policy.
    It cannot prove the policy keeps the package, so the tracked files are checked separately
    at the end: git enumerates them and they share no code with any walk.
    """
    from pathlib import Path

    from sweep_recount import assert_sweep_matches_recount, recount_tree_files

    root = Path(__file__).resolve().parent.parent
    own_name = Path(__file__).name
    ignored = _git_ignored_dirs(root)
    assert_sweep_matches_recount(
        _sweep_scope_paths(),
        recount_tree_files([root], suffixes=(".py",), prune_dir_names={".venv"},
                           prune_rel_dirs=ignored),
        what="the stand-in sweep scope")
    assert_sweep_matches_recount(
        _doc_scope_paths(),
        recount_tree_files([root], suffixes=(".py",), prune_dir_names={".venv"},
                           prune_rel_dirs=ignored, drop_file_names={own_name}),
        what="the docstring row-count scope")
    assert_sweep_matches_recount(
        _history_call_scope_paths(),
        recount_tree_files([root], suffixes=(".py",),
                           prune_dir_names={".venv", "tests"}, prune_rel_dirs=ignored),
        what="the one-spelling call-site scope")
    assert_sweep_matches_recount(
        _kind_set_scope_paths(),
        recount_tree_files([root], suffixes=(".py", ".md"), prune_dir_names={".venv"},
                           prune_rel_dirs=ignored, drop_file_names={own_name}),
        what="the kind-set restatement scope")

    # AND NOTHING GIT TRACKS IS LEFT OUT. Narrowing the walks to "not ignored" must narrow them
    # to the package, not below it: every tracked file of a walk's suffixes is in that walk,
    # minus only the walk's own named exclusion.
    tracked = [root / rel for rel in _git(root, "ls-files", "-z").split("\0")
               if rel and (root / rel).is_file()]
    assert tracked, "git tracks no file under the package, so the check below checks nothing"
    for walked, suffixes, own_exclusion, what in (
            (_sweep_scope_paths(), (".py",), lambda p: False, "the stand-in sweep scope"),
            (_doc_scope_paths(), (".py",), lambda p: p.name == own_name,
             "the docstring row-count scope"),
            (_history_call_scope_paths(), (".py",),
             lambda p: "tests" in p.relative_to(root).parts, "the one-spelling call-site scope"),
            (_kind_set_scope_paths(), (".py", ".md"), lambda p: p.name == own_name,
             "the kind-set restatement scope")):
        walked = set(walked)
        dropped = sorted(p.relative_to(root).as_posix() for p in tracked
                         if p.name.endswith(suffixes) and not own_exclusion(p)
                         and p not in walked)
        assert not dropped, (
            f"{what} does not walk {len(dropped)} file(s) git tracks: {dropped[:5]}. That is the "
            f"package's own source, and a guard that stops reading it passes on nothing")


def test_no_file_in_the_package_restates_the_scrollback_kind_set():
    """MARKDOWN TOO, and that is the point of the scope.

    The row-count guard walks python docstrings, which is where its defect lived. This one lived
    in two docstrings, a module docstring, a plain dict entry that is not a docstring at all, and
    two markdown documents — so a scope shaped like the last defect would have missed most of it.
    `docs/architecture/CAPTURE_PATH_AND_TEARING.md` owns the capture path and names all four kinds
    correctly; everything else should point AT it rather than restate it.

    HONEST LIMITS, both measured rather than reasoned:
      * it catches an INCOMPLETE set, not a WRONG description of one. `opencode_store.py` said
        production "hands the ring window to qwen/hermes/kimi and the full ring to antigravity" —
        all four named, so it passes here, and it was still wrong twice. That shape is the
        retired-claim family above, which is why both guards exist rather than one.
      * it triggers on the CALL token, so a set restated with no `scrollback=` near it — the
        "ring window" phrasing, or a bare bulleted list of kinds — is not caught either. Same
        reason: that is a retired-claim defect wearing a kind list, not a kind-set defect.
    """
    offenders = []
    for path in _kind_set_scope_paths():
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:                                                  # pragma: no cover
            continue
        offenders.extend(f"{path}:{n}" for n in _kind_set_offenders(lines))
    assert not offenders, (
        "these name qwen/hermes/kimi beside the scrollback CALL without naming antigravity or the "
        "measured SCROLLBACK_WIRING_COST in the same sentence. loops.py passes it to FOUR kinds; "
        "point at docs/architecture/CAPTURE_PATH_AND_TEARING.md instead of restating:\n  "
        + "\n  ".join(offenders))


def test_the_kind_set_guard_catches_THE_LINES_THAT_WERE_ACTUALLY_IN_THE_TREE():
    """A guard calibrated only on a clean tree proves the tree is clean, not that it can fire."""
    was_in_the_tree = [
        ["                 (``config.LIVE_PANE_SCROLLBACK``, used for qwen/hermes/kimi) is the "
         "AMPLIFIER,"],
        ["                ``config.LIVE_PANE_SCROLLBACK`` for qwen/hermes/kimi — which selects "
         "the STRIP render, the"],
        ["    Production reads qwen/hermes/kimi with ``scrollback=LIVE_PANE_SCROLLBACK`` — the "
         "strip"],
        ['        "visible screen, while runtime/loops.py reads qwen/hermes/kimi with "',
         '        "scrollback=LIVE_PANE_SCROLLBACK, which selects the strip render"'],
    ]
    for lines in was_in_the_tree:
        assert _kind_set_offenders(lines), (
            f"the kind-set guard does not fire on a line that really shipped: {lines[0]!r}")


def test_the_kind_set_guard_reads_a_SENTENCE_and_not_a_line_window():
    """The three defects the +-2 window had, each as its own case.

    WRAPPED is the one that matters most: it is the same sentence as the control, broken at a
    line end, and the window version was silent on it while firing on the control.
    """
    control = ["Production reads qwen/hermes/kimi with scrollback=LIVE_PANE_SCROLLBACK."]
    wrapped = ["Production reads the ring for qwen, hermes",
               "and kimi with scrollback=LIVE_PANE_SCROLLBACK."]
    assert _kind_set_offenders(control), "the control must fire or nothing below means anything"
    assert _kind_set_offenders(wrapped), (
        "a wrapped trio is silent — the trigger has gone line-local again while the escapes are "
        "read across the sentence, which is the asymmetry this unit was built to remove")

    adjacent = ["Production reads qwen/hermes/kimi with scrollback=LIVE_PANE_SCROLLBACK.",
                "- antigravity's corpus is 19 screens, which is about something else entirely"]
    assert _kind_set_offenders(adjacent), (
        "an unrelated neighbouring bullet mentioning antigravity excused a wrong sentence — the "
        "exemption has to be earned in the sentence making the claim")

    for earned in (["passes scrollback=LIVE_PANE_SCROLLBACK for qwen/hermes/kimi/antigravity."],
                   ["the measured SCROLLBACK_WIRING_COST delta is hermes/kimi/qwen, and it is not "
                    "the set scrollback=LIVE_PANE_SCROLLBACK goes to."]):
        assert not _kind_set_offenders(earned), f"false positive on earned text: {earned[0]!r}"


def test_the_kind_set_guard_does_not_fire_on_a_leak_COUNT():
    """`chain.py` names three kinds beside the word scrollback and is not a claim about capture.

    Verbatim from the tree. The first version of the trigger used the bare word and flagged it,
    which would have taught the next reader that the guard cries wolf — the fastest way to have a
    real hit waved through.
    """
    leak_count = ["  * Three CLIs put rendered tool and code rows straight into the conversation: "
                  "qwen 34, hermes 30,", "    claude 7 (at production scrollback, qwen 66 and "
                  "kimi 12). Those were pinned as an open defect"]
    assert not _kind_set_offenders(leak_count), (
        "the guard fires on a leak-count sentence: the trigger is matching the bare word rather "
        "than the CALL, and a guard that cries wolf is how a real hit gets waved through")
