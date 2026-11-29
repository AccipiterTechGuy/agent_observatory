"""goal_doc.py — the goal doc's lifecycle closes itself: SHIP files it todo/ -> archive/ (T6).

A card's spec doc lives in ``docs/todo/`` (or any repo's own ``.../todo/`` dir) while the
card is pending, recorded on the card as ``spec_file`` (relative to the card's repo — see
``trainctl add/spec --spec-file``). Once a run actually LANDS (a real merge, not a
branch-ready ship), the doc is done: this module ``git mv``s it to the sibling ``archive/``
dir (created if missing), prepends an ARCHIVED banner, and commits the move as an immediate
follow-up to the merge.

Deliberately NOT part of the SU's own ``git merge``/``git push`` (:mod:`conveyor_engine.
loop`'s ``landing_block`` keeps those SU-owned and irreversible) — this is a purely
mechanical, easily-reversible file move over a repo the merge already landed cleanly into,
so it is safe for the engine to do directly and deterministically (and testable without a
live pane/LLM). Every skip path is a NO-OP with an honest reason, never an exception — a
doc-archiving hiccup must never block or fail a ship.
"""
from __future__ import annotations

import subprocess
from datetime import date
from pathlib import Path

__all__ = ["archive_goal_doc"]


def archive_goal_doc(card: dict, *, repo_root: str, run_id: str, merge_hash: str) -> str:
    """``git mv`` the card's recorded ``spec_file`` from its ``todo/`` dir to ``archive/``.

    Returns a one-line, log-ready description of what happened — either
    ``"goal doc archived to <path>"`` or ``"goal doc archive: no-op — <reason>"``. Never
    raises: git/filesystem failures degrade to a no-op line, same as any other skip.
    """
    slug = card.get("slug", "")
    spec_file = (card.get("spec_file") or "").strip()
    if not spec_file:
        return "goal doc archive: no-op — no spec_file recorded on this card"
    if not merge_hash:
        return "goal doc archive: no-op — branch-ready ship (no merge landed)"
    if not repo_root:
        return "goal doc archive: no-op — no repo_root for this run"

    rel = Path(spec_file)
    if rel.is_absolute():
        # Defense in depth: trainctl/train_store normalize an absolute --spec-file that
        # falls under the card's repo to repo-relative AT STORE TIME, but a card can still
        # reach here with one baked in (hand-edited JSON, a direct API call made before the
        # card's repo_path existed, ...). If it resolves inside repo_root, treat it the
        # same as the relative form; otherwise it can never be a todo/-relative path.
        try:
            rel = Path(spec_file).resolve().relative_to(Path(repo_root).resolve())
        except (OSError, ValueError):
            return f"goal doc archive: no-op — {spec_file} is outside the repo"
    if "todo" not in rel.parts:
        return f"goal doc archive: no-op — {spec_file} is not under a todo/ dir"

    src_abs = Path(repo_root) / rel
    if not src_abs.is_file():
        return f"goal doc archive: no-op — {spec_file} not found in repo"

    todo_idx = max(i for i, part in enumerate(rel.parts) if part == "todo")
    dest_parts = list(rel.parts)
    dest_parts[todo_idx] = "archive"
    dest_rel = Path(*dest_parts)
    dest_abs = Path(repo_root) / dest_rel

    try:
        dest_abs.parent.mkdir(parents=True, exist_ok=True)
        mv = subprocess.run(["git", "-C", repo_root, "mv", str(rel), str(dest_rel)],
                            capture_output=True, text=True, timeout=15, encoding="utf-8")
        if mv.returncode != 0:
            return f"goal doc archive: no-op — git mv failed ({mv.stderr.strip()[:200]})"

        banner = (f"> ARCHIVED {date.today().isoformat()} — shipped; "
                  f"card {slug}, run {run_id}, merge {merge_hash}.\n\n")
        body = dest_abs.read_text(encoding="utf-8")
        dest_abs.write_text(banner + body, encoding="utf-8")

        subprocess.run(["git", "-C", repo_root, "add", str(dest_rel)],
                       capture_output=True, text=True, timeout=15, check=True, encoding="utf-8")
        commit = subprocess.run(
            ["git", "-C", repo_root, "commit", "-m",
             f"archive goal doc for {slug} (run {run_id})"],
            capture_output=True, text=True, timeout=15, encoding="utf-8")
        if commit.returncode != 0:
            return (f"goal doc archive: moved to {dest_rel} but commit failed "
                    f"({commit.stderr.strip()[:200]})")
    except (OSError, subprocess.SubprocessError) as exc:
        return f"goal doc archive: no-op — {exc}"

    return f"goal doc archived to {dest_rel.as_posix()}"   # repo-relative: "/" on every OS
