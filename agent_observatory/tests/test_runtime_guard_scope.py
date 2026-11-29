"""Positive control: prove the widened scan scope actually catches something.

`_runtime_sources()` was widened from `app.py + observatory/` to also include
`api/` and `runtime/` so the upcoming route split (routes moving into `api/`)
stays covered by the startup self-check. A scan that silently matches nothing
looks exactly like a scan that passes — this test plants a real mutation under
`api/` and asserts both that the widened scan PICKS IT UP and that the
self-check RAISES on it. Without this, the widening is unproven.
"""
from __future__ import annotations


def test_widened_scan_picks_up_a_file_under_api(tmp_path, monkeypatch):
    import app

    pkg_root = tmp_path
    (pkg_root / "api").mkdir()
    (pkg_root / "api" / "__init__.py").write_text("", encoding="utf-8")
    offender = pkg_root / "api" / "planted_mutator.py"
    offender.write_text(
        "from pathlib import Path\n"
        "def bad():\n"
        "    Path('x').write_text('mutate')\n",
        encoding="utf-8",
    )

    scanned = app._runtime_sources(pkg_root)
    assert offender in scanned, "widened _runtime_sources() must include api/*.py"


def test_widened_scan_picks_up_a_file_under_runtime(tmp_path):
    import app

    pkg_root = tmp_path
    (pkg_root / "runtime").mkdir()
    (pkg_root / "runtime" / "__init__.py").write_text("", encoding="utf-8")
    offender = pkg_root / "runtime" / "planted_mutator.py"
    offender.write_text(
        "import os\n"
        "def bad():\n"
        "    os.remove('x')\n",
        encoding="utf-8",
    )

    scanned = app._runtime_sources(pkg_root)
    assert offender in scanned, "widened _runtime_sources() must include runtime/*.py"


def test_self_check_raises_on_a_planted_mutation_under_api(tmp_path):
    """The end-to-end control: a real write under api/ must abort startup."""
    import app

    pkg_root = tmp_path
    (pkg_root / "api").mkdir()
    (pkg_root / "api" / "__init__.py").write_text("", encoding="utf-8")
    (pkg_root / "api" / "planted_mutator.py").write_text(
        "from pathlib import Path\n"
        "def bad():\n"
        "    Path('x').write_text('mutate')\n",
        encoding="utf-8",
    )

    try:
        app._self_check_sources(pkg_root)
    except RuntimeError as exc:
        assert "planted_mutator.py" in str(exc)
    else:
        raise AssertionError("self-check must raise on a planted mutation under api/")


def test_self_check_raises_on_a_planted_mutation_under_runtime(tmp_path):
    import app

    pkg_root = tmp_path
    (pkg_root / "runtime").mkdir()
    (pkg_root / "runtime" / "__init__.py").write_text("", encoding="utf-8")
    (pkg_root / "runtime" / "planted_mutator.py").write_text(
        "import os\n"
        "def bad():\n"
        "    os.remove('x')\n",
        encoding="utf-8",
    )

    try:
        app._self_check_sources(pkg_root)
    except RuntimeError as exc:
        assert "planted_mutator.py" in str(exc)
    else:
        raise AssertionError("self-check must raise on a planted mutation under runtime/")


def test_the_live_package_walk_cannot_go_vacuous():
    """The planted-offender controls above prove the SCANNER works; nothing proved the
    REAL root walk is non-empty — ``_runtime_sources(app._PKG_ROOT)`` scanning zero
    files is a startup self-check that checks nothing, passing silently on every boot.
    The scanned set must equal an independent recount (os.walk pruned by bare dir NAME
    — root-relative by construction), failing in BOTH directions."""
    import app
    from sweep_recount import assert_sweep_matches_recount, recount_tree_files

    pkg_root = app._PKG_ROOT
    app_py = pkg_root / "app.py"
    assert app_py.is_file(), f"app.py missing — the self-check root is wrong: {pkg_root}"
    recounted = recount_tree_files(
        [pkg_root / "observatory", pkg_root / "api", pkg_root / "runtime"],
        suffixes=(".py",), prune_dir_names={"__pycache__"}) | {app_py.resolve()}
    assert_sweep_matches_recount(
        app._runtime_sources(pkg_root), recounted,
        what="the runtime self-check source walk")
