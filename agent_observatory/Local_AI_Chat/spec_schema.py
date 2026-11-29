"""Repo-path normalisation — the item-11 tilde-contraction rule (pure, no I/O).

Post-BAKER→TRAIN (M3, the EXCISION): the YAML launch-spec schema this module once
seeded — ``parse_spec_yaml`` / ``validate_spec`` / ``canonicalize_spec`` and the
six-required-field shape — went out with the stamp/plan legacy (the baker now ships an
idea onto the Crew Train via ``tools.inject_train_card``; see
``Local_AI_Chat/BAKER_TO_TRAIN_MIGRATION.md``). What SURVIVES is the one pure
helper still wanted OUTSIDE the dead flow: :func:`contract_repo_path`, the tilde-contraction
that hides the operator's home/username from any stored/displayed path.

Callers today:
  * ``operator_settings.store`` — contracts the wavefront workspace path for storage;
  * ``train_store`` mirrors the same shapes in its own ``_contract_repo_path``;
  * the baker's ``inject_train_card`` tool carries its OWN salvaged copy
    (``tools._canonical_repo_path``) so the Holy lane stays self-sufficient.

Dependency-light: only the standard library. Nothing here touches the filesystem, the
network, a crew, or a model.
"""

from __future__ import annotations

import os
from pathlib import Path

from common import repo_path as _rp   # the OS-specific path mechanics, shared

__all__ = [
    "SpecPathError",
    "contract_repo_path",
]


class SpecPathError(ValueError):
    """Raised when a ``repo_path`` cannot be normalised to a safe canonical form."""


# --- repo_path normalisation (item 11) -------------------------------------

def contract_repo_path(raw: str, *, home: str | None = None) -> str:
    """Normalise a ``repo_path`` into its canonical, TILDE-CONTRACTED form.

    Accepts the three shapes a path may arrive in (item 11 lets the user code
    wherever they like)::

        agent_observatory_v1/x   (bare relative, taken as home-relative)
                                 -> ~/agent_observatory_v1/x
        ~/x                      (already tilde)        -> ~/x   (idempotent)
        /home/<you>/x            (absolute UNDER home)  -> ~/x   (username hidden)
        /srv/x                   (absolute OUTSIDE home) -> /srv/x (nothing to hide)

    The operator's home/username NEVER survives into the returned form for anything
    under home — that is the whole point: the stored value shows ``~/…``. Absolute
    paths outside home have nothing personal to hide, so they pass through (normalised,
    which also collapses any ``..`` — so a sneaky ``/srv/../home/<you>/x`` can't dodge
    the contraction).

    ``home`` defaults to the CURRENT operator's home (``Path.home()``). This reads the
    HOME anchor only; it NEVER probes the target path on disk, so this stays a PURE
    shape/normalisation step.

    Raises :class:`SpecPathError` for input that cannot be a target repo:
      * ``~`` / ``~/`` alone (home itself is not a repo — give a subfolder);
      * a relative or ``~`` path whose resolved form escapes UPWARD out of home via
        ``..`` (e.g. ``../../etc``).
    """
    if not isinstance(raw, str):
        raise SpecPathError(f"repo_path must be a string, got {type(raw).__name__}")
    s = raw.strip()
    if not s:
        raise SpecPathError("repo_path is empty")

    home_norm = _rp.home_anchor(home)

    # Absolute: normalise (collapsing '..') THEN decide under/outside home. A Windows drive path
    # (C:\\work\\x) is absolute too — see common/repo_path.py.
    if _rp.is_absolute(s):
        resolved = os.path.normpath(s)
        if _rp.same(resolved, home_norm):
            raise SpecPathError(
                "repo_path is your home directory itself, not a repo — give a subfolder"
            )
        if _rp.under(resolved, home_norm):
            return _rp.tilde(resolved, home_norm)
        return _rp.outside(resolved)  # outside home — nothing personal to hide

    # Tilde form: ~ / ~/rest (a bare '~user' is unsupported).
    is_tilde, rest = _rp.tilde_rest(s)
    if is_tilde:
        if _rp.is_bare_home(s):
            raise SpecPathError(
                "repo_path '~' is your home directory, not a repo — give a subfolder"
            )
        if rest is None:
            raise SpecPathError(f"repo_path {raw!r}: unsupported '~user' form — use '~/…'")
    else:
        rest = s  # bare relative == home-relative

    resolved = os.path.normpath(os.path.join(home_norm, rest))
    if _rp.same(resolved, home_norm):
        raise SpecPathError("repo_path resolves to your home directory itself, not a repo")
    if _rp.under(resolved, home_norm):
        return _rp.tilde(resolved, home_norm)
    raise SpecPathError(
        f"repo_path {raw!r} escapes your home directory via '..' — refused"
    )
