"""Locks the shared pyte render in ``colour_transcript`` and the contract on where it may be called.

The render turns a raw ring into attribute-carrying cell runs; the live Conversation re-parse
(``colour_reparse``) is its only production caller, and it must never reach the ~8s archive sweep.
"""
import pytest

pyte = pytest.importorskip("pyte")

from pathlib import Path  # noqa: E402

from observatory import colour_transcript as ct  # noqa: E402


def _area_py_files(*areas):
    """Every .py under the named hot-path areas — the never-wired scans' real list."""
    root = Path(__file__).resolve().parent.parent
    return sorted(p for area in areas for p in (root / area).rglob("*.py"))


def _ptyd_py_files():
    """The ptyd package tree — scanned for the same never-wired contract."""
    ptyd = Path(__file__).resolve().parent.parent.parent / "pty_terminal"
    return sorted(ptyd.rglob("*.py")) if ptyd.is_dir() else []


def _render(raw, cols=40, rows=4):
    return ct.render(raw, cols, rows)


RED_FG = "\x1b[38;2;255;0;0m"
GREY_BG = "\x1b[48;2;55;55;55m"
RESET = "\x1b[0m"


def test_render_preserves_per_cell_attributes():
    """The whole premise: attributes survive into the rendered grid. String-searching the RAW
    stream cannot work — the ring positions text with cursor moves, so a word is not contiguous in
    the byte stream."""
    pane = _render(f"plain {RED_FG}red{RESET} plain")
    runs = pane.runs_for("red")
    assert runs and runs[0].fg == "ff0000"


def test_a_span_inside_prose_is_read_on_its_own_cells():
    """`runs_for` must return only the runs that DRAW the needle, not every run on its line: the line
    holding `shlex` is mostly prose, so a whole-line read would report the prose colour for it."""
    pane = _render(f"the auditor found {RED_FG}shlex{RESET} in the output")
    assert {r.fg for r in pane.runs_for("shlex")} == {"ff0000"}   # NOT the surrounding prose colour
    assert {r.fg for r in pane.runs_for("the auditor found")} == {"default"}
    assert pane.runs_for("not on screen") == []


# ── the CONTRACT: where this code may be called from ─────────────────────────

def test_the_render_is_never_wired_into_the_sweep_or_ptyd():
    """Rendering a full ring is far heavier than the stripped capture the archive sweep takes every
    ~8s across every pane, so the render must run ONLY on an explicit request — the live
    Conversation re-parse (through ``colour_reparse``) or the classifier's CLI. And ptyd stays a
    dumb, fast byte pipe: no render code there, no cross-package import in either direction,
    nothing added to its hot path.

    Pinned as a test because this is the kind of contract that erodes by accident — someone wires
    it into the sweep "just to keep the colours fresh" and every pane pays the cost.
    """
    root = Path(__file__).resolve().parent.parent
    offenders = []
    for path in _area_py_files("runtime", "api"):
        if "colour_transcript" in path.read_text(encoding="utf-8", errors="replace"):
            offenders.append(str(path.relative_to(root)))
    assert not offenders, f"the render must not be called from the sweep/API: {offenders}"

    in_ptyd = [str(p) for p in _ptyd_py_files()
               if "colour_transcript" in p.read_text(encoding="utf-8", errors="replace")]
    assert not in_ptyd, f"ptyd must not reference the render module: {in_ptyd}"


def test_pane_live_reaches_the_render_only_through_colour_reparse():
    """The positive half of the scan above: ``api/pane_live.py`` uses the render, but only through
    the ``colour_reparse`` sibling, so the name ``colour_transcript`` stays out of ``api/``."""
    src = (Path(__file__).resolve().parent.parent / "api" / "pane_live.py").read_text(encoding="utf-8")
    assert "from colour_reparse import reparse_conversation" in src
    assert "colour_transcript" not in src


def test_the_never_wired_scans_walk_the_tree_they_claim():
    """Both scans above passed for months with no guard of their own: a root mistake or
    an over-eager filter would scan zero files and report the contract as holding. The
    scanned sets must equal an independent recount of the same scopes (os.walk pruned by
    bare dir NAME — root-relative by construction), failing in BOTH directions."""
    from sweep_recount import assert_sweep_matches_recount, recount_tree_files

    root = Path(__file__).resolve().parent.parent
    assert_sweep_matches_recount(
        _area_py_files("runtime", "api"),
        recount_tree_files([root / "runtime", root / "api"], suffixes=(".py",)),
        what="the render api+runtime never-wired scan")
    ptyd = root.parent / "pty_terminal"
    assert ptyd.is_dir(), "pty_terminal/ missing from this checkout — the ptyd scan is vacuous"
    assert_sweep_matches_recount(
        _ptyd_py_files(),
        recount_tree_files([ptyd], suffixes=(".py",)),
        what="the render ptyd never-wired scan")
