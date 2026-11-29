"""repo_probe — classify a departure target's git state (PURE, side-effect-free).

The card's sealed 📁 ``repo_path`` names WHERE the crew works. Before departure the
engine must know whether that folder is already a git repository ROOT, a plain
(non-git) folder, or missing — so T2b can ``git init`` a brand-new folder exactly
like the Holy launch rule, and NEVER silently operate on some parent repository.

This module is the READ-ONLY classifier only: it makes NO git call and NO filesystem
mutation. It answers one question from the directory layout alone.

``git_root`` = the path IS its own git toplevel — it carries ``.git`` HERE (a ``.git``
directory for a normal clone, or a ``.git`` FILE for a linked worktree/submodule).
Equivalently: ``git rev-parse --show-toplevel`` from this path would return THIS path.

``non_git`` = no ``.git`` HERE — even when the folder is nested inside some parent
repository. The departure will ``git init`` THIS folder, never the parent (Holy launch
rule): a plain subdir of a repo is still ``non_git`` to us, and the parent stays
untouched.

``missing`` = not an existing directory on this machine.
"""
from __future__ import annotations

import os

GIT_ROOT = "git_root"
NON_GIT = "non_git"
MISSING = "missing"


def classify(resolved_path: str) -> str:
    """Classify an ABSOLUTE resolved path as ``git_root`` / ``non_git`` / ``missing``.

    Expects the already-expanded absolute path (see
    ``train_store._resolve_repo_path``). Pure: only ``os.path`` stat checks, no git
    subprocess, no writes. A ``.git`` entry (dir OR file) directly in the folder makes
    it its own git root; its absence — even inside a parent repo — is ``non_git``.
    """
    if not os.path.isdir(resolved_path):
        return MISSING
    if os.path.exists(os.path.join(resolved_path, ".git")):
        return GIT_ROOT
    return NON_GIT
