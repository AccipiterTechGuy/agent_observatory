"""The path mechanics of the tilde-canonical ``repo_path`` — one copy, every OS.

Three places store a card/settings repo path in the portable ``~/…`` form, each with its own
error type and wording: ``train_store._contract_repo_path``, ``Local_AI_Chat/tools.
_canonical_repo_path`` and ``Local_AI_Chat/spec_schema.contract_repo_path``. They share these
helpers so the OS-specific parts are decided once:

* a Windows drive path (``C:\\work\\x``) is absolute — testing ``startswith("/")`` alone made it
  "home-relative" and then refused it as escaping home;
* paths compare case-insensitively where the OS does (``os.path.normcase``);
* the stored form uses ``/`` on every OS (``~/proj/x``, ``D:/work/x``, ``/srv/x``) —
  ``expanduser`` / the Windows APIs take it back as-is;
* ``~\\rest`` is accepted as the tilde form only where ``\\`` IS the separator.

Pure: stdlib only, reads the HOME anchor, never touches the disk.
"""
from __future__ import annotations

import os
from pathlib import Path


def home_anchor(home: str | None = None) -> str:
    return os.path.normpath(home if home is not None else str(Path.home()))


def is_absolute(s: str) -> bool:
    return s.startswith("/") or os.path.isabs(s)


def same(a: str, b: str) -> bool:
    return os.path.normcase(a) == os.path.normcase(b)


def under(path: str, home_norm: str) -> bool:
    return os.path.normcase(path).startswith(os.path.normcase(home_norm) + os.sep)


def _slashes(path: str) -> str:
    return path.replace(os.sep, "/") if os.sep != "/" else path


def tilde(path: str, home_norm: str) -> str:
    """``~/`` + the path below home, with ``/`` separators."""
    return "~/" + _slashes(os.path.relpath(path, home_norm))


def outside(path: str) -> str:
    """A path outside home, stored with ``/`` separators (unchanged on POSIX)."""
    return _slashes(path)


def tilde_rest(s: str):
    """``(is_tilde_form, rest)``: ``rest`` after ``~/`` (or ``~\\`` where that is the separator);
    ``None`` rest means a tilde form that is NOT ``~/…`` (``~``, ``~/``, ``~user``)."""
    if not s.startswith("~"):
        return False, None
    seps = ("/", os.sep) if os.sep != "/" else ("/",)
    for sep in seps:
        if s.startswith("~" + sep) and len(s) > 2:
            return True, s[2:]
    return True, None


def is_bare_home(s: str) -> bool:
    return s in ("~", "~/") or (os.sep != "/" and s == "~" + os.sep)
