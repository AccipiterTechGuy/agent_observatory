"""Read-only git working-tree changes for a pane's agent cwd ("what code was modified").

STRICTLY READ-ONLY. Runs only `git` QUERY subcommands (rev-parse / config --get-regexp /
status / diff / log) in the agent's working directory and reads /proc (via transcript) to find
that cwd. It never writes a file, never mutates a repo, never touches any daemon — so the
read-only startup self-check stays green (git query args contain no forbidden token).

RUNS NOTHING THE REPOSITORY SUPPLIES (security audit 2026-11-14, item 5). The cwd is wherever an
agent went, so its ``.git/config`` (plus anything that config ``include``s), ``.gitattributes``,
``.git/info/attributes`` and hooks may have been written by whoever wrote that repository — and
the route that calls this is a GET, which any web page can fire. Plain ``git status`` /
``git diff`` / ``git log`` execute programs named there: the ``core.fsmonitor`` hook, a
``filter.<driver>.clean`` / ``.process`` (status and diff run the clean filter to compare a
modified file; diff also smudges for an external diff), ``diff.external`` /
``diff.<driver>.command`` / ``.textconv``, ``gpg.program`` under ``log.showSignature``, the
post-index-change hook (status rewrites the index), each submodule's own config (status recurses
into submodules), and — in a partial clone — a lazy fetch from the promisor remote, which runs
that remote's ``ext::`` command / ``uploadpack`` / ``core.sshCommand``. So every call here:

* passes ``--no-optional-locks`` (no index write → no index hook), ``-c core.fsmonitor=`` (empty
  is "off" on every git version; ``false`` would be run as a hook PATH by git < 2.36),
  ``-c core.hooksPath=<devnull>`` (no hook can be found), ``-c log.showSignature=false``,
  ``-c safe.bareRepository=explicit`` (no bare repository planted inside the cwd is discovered)
  and ``--no-pager``;
* runs with ``GIT_NO_LAZY_FETCH=1`` and ``GIT_ALLOW_PROTOCOL=`` (empty: no transport at all), so
  a missing object is an error, never a fetch;
* ``diff`` gets ``--no-ext-diff --no-textconv --ignore-submodules=all``, ``status`` gets
  ``--ignore-submodules=all``, ``log`` gets ``--no-show-signature``;
* filter drivers have no off switch on the command line and their NAMES come from attributes
  the repo writes, so they are enumerated (``git config --get-regexp '^filter[.]'`` reads the
  config, includes and worktree config without running anything) and each one found is blanked
  with ``-c filter.<name>.{clean,smudge,process}=`` + ``required=false`` (an empty command is a
  no-op filter). If that enumeration fails, or a name cannot be expressed as a ``-c`` key, the
  repo is NOT read (fail closed: ``ok`` False, the panel hides).

Cost: in a git-lfs repo a modified LFS file is compared/diffed as its raw content instead of
through ``git lfs clean``; submodule changes are not listed. Both are display-only.
"""
from __future__ import annotations

import os
import subprocess
from typing import List, Optional

from . import transcript

_GIT_TIMEOUT_S = 6
_DIFF_CAP = 200_000     # cap the unified diff we ship to the UI

# Global options for EVERY git call on an agent's cwd (see the module docstring).
_SAFE_OPTS = (
    "--no-pager", "--no-optional-locks",
    "-c", "core.fsmonitor=",
    "-c", f"core.hooksPath={os.devnull}",
    "-c", "log.showSignature=false",
    "-c", "safe.bareRepository=explicit",
)
# Per-subcommand options that switch off the repo-configurable program hooks of that command.
_SAFE_SUBCMD_OPTS = {
    "diff": ("--no-ext-diff", "--no-textconv", "--ignore-submodules=all"),
    "status": ("--ignore-submodules=all",),
    "log": ("--no-show-signature",),
}
_SAFE_ENV = {
    "GIT_NO_LAZY_FETCH": "1",       # a partial clone's missing object is an error, not a fetch
    "GIT_ALLOW_PROTOCOL": "",       # set-but-empty allow-list: no transport may run
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_OPTIONAL_LOCKS": "0",
}
_FILTER_KEYS = ("clean", "smudge", "process")


class _Unsafe(Exception):
    """The repo's filter drivers could not be enumerated/neutralized — do not read it."""


def _run(cwd: str, args: list, extra: tuple = (), timeout: float = _GIT_TIMEOUT_S):
    sub = args[0] if args else ""
    argv = ["git", *_SAFE_OPTS, *extra, "-C", str(cwd), sub,
            *_SAFE_SUBCMD_OPTS.get(sub, ()), *args[1:]]
    return subprocess.run(
        argv, check=False, timeout=timeout, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
        env={**os.environ, **_SAFE_ENV})


def _git(cwd: str, args: list, extra: tuple = ()) -> str:
    """Run a read-only, hardened `git -C cwd <args>`; stdout on success, '' otherwise."""
    try:
        p = _run(cwd, args, extra)
        return p.stdout if p.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError, ValueError):
        return ""


def _filter_overrides(cwd: str) -> tuple:
    """``-c`` pairs that blank every ``filter.<name>`` driver the repo's config defines.

    Raises ``_Unsafe`` when the config cannot be read (anything but rc 0 = matches / 1 = none) or
    a driver name cannot be written as a ``-c`` key (git splits ``-c`` at the first ``=``)."""
    try:
        p = _run(cwd, ["config", "--null", "--name-only", "--get-regexp", r"^filter[.]"])
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise _Unsafe(str(exc)) from exc
    if p.returncode == 1:
        return ()
    if p.returncode != 0:
        raise _Unsafe(f"git config exited {p.returncode}")
    names: List[str] = []
    for key in p.stdout.split("\0"):
        key = key.strip("\n")
        if not key:
            continue
        sub, dot, _var = key[len("filter."):].rpartition(".")
        if not dot or not sub:          # "filter.<var>" with no driver name: not a driver
            continue
        if "=" in sub or "\n" in sub or "\0" in sub:
            raise _Unsafe(f"unrepresentable filter driver name {sub!r}")
        if sub not in names:
            names.append(sub)
    out: List[str] = []
    for name in names:
        for k in _FILTER_KEYS:
            out += ["-c", f"filter.{name}.{k}="]
        out += ["-c", f"filter.{name}.required=false"]
    return tuple(out)


def run_readonly_git(cwd: str, args: list, *, timeout: float = _GIT_TIMEOUT_S):
    """One read-only git query in a directory an agent works in, with every hardening above (the
    filter drivers included) — for read paths outside this module (the /train worktrees listing).
    Returns the CompletedProcess; raises RuntimeError when the repo's filter drivers cannot be
    neutralized (fail closed), or OSError / SubprocessError like subprocess.run."""
    try:
        extra = _filter_overrides(cwd)
    except _Unsafe as exc:
        raise RuntimeError(f"repository config not readable safely: {exc}") from exc
    return _run(cwd, args, extra, timeout=timeout)


def for_cwd(cwd: Optional[str], edits: Optional[list] = None) -> dict:
    """Working-tree changes for a directory, optionally SCOPED to one agent's files.

    Returns {ok, repo, cwd, head, files:[{status,path,edits}], diff, scoped, edited_total}.
    ``diff`` is `git diff HEAD` (tracked changes vs the last commit), capped.

    When ``edits`` (``[{"path": <abs>, "count": n}]``) is given and non-empty, BOTH the diff and
    the status are restricted to exactly those paths — i.e. "what THIS agent changed" — and
    ``scoped`` is True. Each returned file is annotated with the agent's edit ``count`` for it.
    Without ``edits`` it is the full shared working-tree diff (``scoped`` False).

    Phase E note: the per-agent edit list used to come from the agent's on-disk JSONL
    (the removed ``transcript`` reader) — the app now calls this with ``edits=[]`` (unscoped).
    Screen-derived ``code_history`` could re-supply scoping later if per-agent scoping is wanted.

    Caveat (documented, not a bug): if two agents edited the SAME file, that file's diff is
    their COMBINED working-tree change — git cannot split one work tree's hunks by author.
    """
    empty = {"ok": False, "repo": False, "cwd": "", "head": "", "files": [],
             "diff": "", "scoped": False, "edited_total": 0}
    if not cwd:
        return empty
    if _git(cwd, ["rev-parse", "--is-inside-work-tree"]).strip() != "true":
        return {**empty, "ok": True, "cwd": str(cwd)}
    try:
        neutral = _filter_overrides(cwd)
    except _Unsafe:
        return {**empty, "repo": True, "cwd": str(cwd)}     # fail closed: do not read this repo

    scope = [e["path"] for e in edits if e.get("path")] if edits else []
    scoped = bool(scope)
    pathspec = (["--", *scope] if scoped else [])

    # Map a porcelain path (repo-relative) back to absolute so we can attach this agent's
    # per-file edit count (edits are keyed by absolute path).
    top = _git(cwd, ["rev-parse", "--show-toplevel"], neutral).strip()
    by_abs = {os.path.normpath(e["path"]): e.get("count", 0) for e in (edits or [])}

    files = []
    for line in _git(cwd, ["status", "--porcelain", *pathspec], neutral).splitlines():
        if len(line) >= 4:
            rel = line[3:]
            if " -> " in rel:  # rename/copy porcelain: "old -> new" — use the destination path
                rel = rel.split(" -> ", 1)[1]
            abs_p = os.path.normpath(os.path.join(top, rel)) if top else rel
            files.append({"status": line[:2].strip(), "path": rel,
                          "edits": by_abs.get(abs_p)})
    diff = _git(cwd, ["diff", "HEAD", *pathspec], neutral)
    if len(diff) > _DIFF_CAP:
        diff = diff[:_DIFF_CAP] + "\n… (diff truncated)"
    head = _git(cwd, ["log", "-1", "--format=%h %s"], neutral).strip()
    return {"ok": True, "repo": True, "cwd": str(cwd), "head": head, "files": files,
            "diff": diff, "scoped": scoped, "edited_total": len(by_abs)}


def for_pane(pane_pid, edits: Optional[list] = None) -> dict:
    """Working-tree changes for the agent running under a pane (optionally scoped)."""
    return for_cwd(transcript.cwd_for(pane_pid), edits=edits)
