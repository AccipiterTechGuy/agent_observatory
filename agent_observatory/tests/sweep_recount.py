"""The independent recount every tree sweep in these suites is checked against.

INCIDENT CLASS (2026-08-10): a sweep whose skip filter matched ABSOLUTE path parts
scanned ZERO files in any checkout living beneath a skipped directory name
(``.train-worktrees/<run>/``) and reported green — for an entire multi-hundred-commit
run. A sweep's own iterator can never prove it is non-vacuous: the count has to come
from a SECOND enumeration that shares no code with the sweep. This module is that
enumeration.

``os.walk`` pruned top-down is root-relative BY CONSTRUCTION — ``dirnames`` are bare
names, never full paths — so the absolute-parts failure mode does not exist here. The
recount shares only the policy DATA (the skip-name sets) with the sweep it checks; when
the two disagree, the sweep's own walk is what changed. Set equality fails in BOTH
directions: too few (the vacuous case) and implausibly many (a skip rule that stopped
skipping). Every consumer asserts through ``assert_sweep_matches_recount`` so the
failure always names the sweep, both counts, and a sample of the difference.
"""
from __future__ import annotations

import os
from pathlib import Path


def recount_tree_files(roots, *, suffixes, prune_dir_names=frozenset(),
                       prune_dir_prefixes=(), prune_dir_suffixes=(),
                       prune_rel_dirs=frozenset(),
                       drop_file_names=frozenset(), recursive=True):
    """Re-enumerate the ``suffixes`` files under ``roots``, independently of any sweep.

    The policy is DATA at the call site; the walk mechanics live here once:
      * ``prune_dir_names``    — directory names never descended into. Matched as bare
                                 NAMES, which is what makes this enumeration
                                 root-relative by construction;
      * ``prune_dir_prefixes`` — directory names starting thus (the dot-dir case);
      * ``prune_dir_suffixes`` — directory names ending thus (the ``.egg-info`` case,
                                 and the "anything ending in venv" rule);
      * ``prune_rel_dirs``     — directories named by their path RELATIVE to the root they
                                 were found under, for policy that must not over-match on a
                                 bare name (git's own ignored-directory list, where
                                 ``agent_observatory/space_hub`` must not also skip a
                                 tracked ``space_hub`` elsewhere). Still root-relative by
                                 construction: the path compared is built from the walk's
                                 own root, never from an absolute prefix;
      * ``drop_file_names``    — individual file names excluded (a guard's own module,
                                 which quotes its forbidden strings on purpose);
      * ``recursive=False``    — only the roots' immediate files (the shallow-glob
                                 case, e.g. ``directory.glob("*.py")``).

    Returns a set of resolved ``Path``s. A root that does not exist contributes
    nothing; the assert below turns that into a loud failure instead of a quiet pass.
    """
    found = set()
    for root in roots:
        root = Path(root).resolve()
        if not root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            here = Path(dirpath)
            dirnames[:] = sorted(
                d for d in dirnames
                if d not in prune_dir_names
                and not any(d.startswith(pfx) for pfx in prune_dir_prefixes)
                and not any(d.endswith(sfx) for sfx in prune_dir_suffixes)
                and (not prune_rel_dirs
                     or (here / d).relative_to(root).as_posix() not in prune_rel_dirs)
            )
            for name in filenames:
                if name in drop_file_names or not name.endswith(suffixes):
                    continue
                found.add(Path(dirpath) / name)
            if not recursive:
                dirnames[:] = []
    return found


def assert_sweep_matches_recount(swept, recounted, *, what):
    """The scanned-file count floor, derived from the tree, failing in BOTH directions.

    ``swept`` MUST be the sweep's own file list, never a reconstruction of it — a
    private copy is the relationship that let earlier scope guards grade a list the
    guard did not walk. ``recounted`` is ``recount_tree_files`` over the same intended
    scope. ``what`` names the sweep in the failure message.
    """
    swept = {Path(p).resolve() for p in swept}
    recounted = {Path(p).resolve() for p in recounted}
    assert recounted, (
        f"{what}: the independent recount found ZERO files — the scope roots are "
        f"wrong, so this sweep would pass on an empty tree")
    assert swept, (
        f"{what}: the sweep yielded ZERO files out of the {len(recounted)} present — "
        f"it is scanning nothing and reporting green (the vacuous-sweep incident class)")
    missing = recounted - swept
    extra = swept - recounted
    assert not missing and not extra, (
        f"{what}: the sweep walked {len(swept)} files but an independent recount of "
        f"the same scope finds {len(recounted)} — the sweep's own filter is eating "
        f"files, or it stopped skipping what it must skip. BOTH directions fail here.\n"
        f"  missing from the sweep ({len(missing)}): "
        f"{[p.name for p in sorted(missing)[:5]]}\n"
        f"  unexpected in the sweep ({len(extra)}): "
        f"{[p.name for p in sorted(extra)[:5]]}"
    )
