"""Guard: the BAKER→TRAIN M3 excision stays excised.

Negative-space invariants that would silently regress if the stamp/plan legacy crept
back (a resurrected route, a re-added import, stamp bread returning to /talk). Kept
deliberately simple + fast (static scans + the app's route table) so it runs everywhere.

See Local_AI_Chat/BAKER_TO_TRAIN_MIGRATION.md §"The surgery (S2)".
"""
from __future__ import annotations

import re
from pathlib import Path

import app
from route_introspect import effective_routes, route_paths

_PKG_ROOT = app._PKG_ROOT                       # agent_observatory/
_COMPANION = _PKG_ROOT / "Local_AI_Chat"


# --- 1. no /plan/ route except the 410 tombstone ---------------------------

def test_no_plan_route_except_tombstone():
    plan_routes = [
        r for r in effective_routes(app.app)
        if getattr(r, "path", "").startswith("/plan")
    ]
    # Exactly the two tombstone paths, and BOTH bound to the tombstone endpoint.
    paths = sorted(getattr(r, "path", "") for r in plan_routes)
    assert paths == ["/plan", "/plan/{slug}"], paths
    for r in plan_routes:
        assert getattr(r, "endpoint", None).__name__ == "plan_tombstone"


def test_holy_specs_stamp_routes_are_gone():
    paths = route_paths(app.app)
    assert not any(p.startswith("/api/holy/specs") for p in paths)
    assert "/api/holy/save-plan" not in paths


# --- 2. the deleted modules are gone and imported nowhere ------------------

def test_deleted_modules_do_not_exist():
    for name in (
        "stamps.py", "launch_bridge.py", "spec_io.py", "validator.py",
        "crew_registry.py", "crew_registry.yaml",
    ):
        assert not (_COMPANION / name).exists(), f"{name} must stay deleted"


#: Directory names the import sweep never scans — matched against ROOT-RELATIVE parts,
#: never absolute ones (matching absolute parts is the vacuous-green incident class: a
#: checkout living under a skipped name scans zero files and passes).
_IMPORT_SWEEP_SKIP = {".venv", "venv", "__pycache__", "site-packages", "node_modules"}


def _import_sweep_files():
    """Every .py under agent_observatory the import sweep walks — the guard's real list."""
    return sorted(p for p in _PKG_ROOT.rglob("*.py")
                  if not set(p.relative_to(_PKG_ROOT).parts) & _IMPORT_SWEEP_SKIP)


def test_no_stamps_or_launch_bridge_import_anywhere():
    """No source file may import the excised ``stamps`` / ``launch_bridge`` modules.

    Scans every .py under agent_observatory (skipping venvs/caches). Matches real import
    statements only, so a prose mention of the words in a docstring/comment (e.g. this
    file, ARCHIVE.md) does not trip it."""
    import_re = re.compile(
        r"^\s*(?:from\s+\S*\b(?:stamps|launch_bridge)\b\s+import\b"
        r"|import\s+(?:\S*\.)?(?:stamps|launch_bridge)\b"
        r"|from\s+Local_AI_Chat\s+import\s+[^#\n]*\b(?:stamps|launch_bridge)\b)",
        re.MULTILINE,
    )
    offenders: list[str] = []
    for py in _import_sweep_files():
        text = py.read_text(encoding="utf-8", errors="replace")
        if import_re.search(text):
            offenders.append(str(py.relative_to(_PKG_ROOT)))
    assert offenders == [], f"excised modules still imported by: {offenders}"


def test_the_import_sweep_walks_the_whole_package():
    """The sweep had NO guard of its own: a skip-set or root mistake would scan zero
    files and report the excision as holding. The scanned set must equal an independent
    recount of the same scope, failing in BOTH directions."""
    from sweep_recount import assert_sweep_matches_recount, recount_tree_files

    assert_sweep_matches_recount(
        _import_sweep_files(),
        recount_tree_files([_PKG_ROOT], suffixes=(".py",),
                           prune_dir_names=_IMPORT_SWEEP_SKIP),
        what="the excised-module import sweep")


# --- 3. /talk HTML carries no stamp bread / cooked-plans list --------------

def test_talk_html_has_no_stamp_bread_or_plans_list():
    # /talk renders talk_station.html (the browser talk.html retired on 2026-10-30)
    talk = (_PKG_ROOT / "templates" / "talk_station.html").read_text(encoding="utf-8")
    for gone in (
        'id="holy-bake"',
        "This reply looks like a launch spec",
        'id="holy-plans-list"',
        'id="holy-plans-toggle"',
        "Cooked plans",
    ):
        assert gone not in talk, f"stamp/plan bread {gone!r} must be gone from /talk"


# --- 4. the specs archive stays on disk ------------------------------------

def test_specs_archive_folder_still_exists():
    specs = _COMPANION / "specs"
    assert specs.is_dir(), "the cooked-specs folder must stay on disk (archive policy)"
    assert (specs / "archive").is_dir(), "the specs/archive/ folder must stay on disk"
    # The tombstone note explains archived specs; it is needed wherever any are kept.
    if any(specs.glob("*.yaml")) or any((specs / "archive").glob("*.yaml")):
        assert (specs / "ARCHIVE.md").is_file(), "the archive tombstone note must be present"
