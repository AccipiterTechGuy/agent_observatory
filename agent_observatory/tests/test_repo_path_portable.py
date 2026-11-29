"""The tilde-canonical repo_path under WINDOWS path rules, checked on any OS.

Three stores keep a card/settings repo path in the portable ``~/…`` form, each through
``common/repo_path.py``. On Windows they stored ``~/proj\\x`` and refused a drive path outside
home (``D:\\work\\x``) as "escapes your home". This swaps in ``ntpath`` / ``os.sep="\\"`` for the
duration of each call, so the Windows behaviour is pinned on the Linux box that runs the suite.
"""
from __future__ import annotations

import ntpath
import os

import pytest

import train_store
from Local_AI_Chat import spec_schema, tools

_FNS = [spec_schema.contract_repo_path, train_store._contract_repo_path,
        tools._canonical_repo_path]
_HOME = r"C:\Users\Me"


@pytest.fixture()
def windows_paths(monkeypatch):
    monkeypatch.setattr(os, "path", ntpath)
    monkeypatch.setattr(os, "sep", "\\")


@pytest.mark.parametrize("fn", _FNS, ids=lambda f: f.__module__)
@pytest.mark.parametrize("raw, stored", [
    (r"C:\Users\Me\proj\x", "~/proj/x"),          # under home: tilde + forward slashes
    (r"c:\users\ME\proj\x", "~/proj/x"),          # Windows compares case-insensitively
    (r"D:\work\x", "D:/work/x"),                  # outside home: kept, not refused
    ("~/proj/x", "~/proj/x"),
    (r"~\proj\x", "~/proj/x"),                    # the Windows spelling of the tilde form
    ("proj/x", "~/proj/x"),
    ("/srv/outside", "/srv/outside"),
])
def test_windows_paths_store_the_portable_form(fn, raw, stored, windows_paths):
    assert fn(raw, home=_HOME) == stored


@pytest.mark.parametrize("fn", _FNS, ids=lambda f: f.__module__)
@pytest.mark.parametrize("raw", ["~", "~\\", r"C:\Users\Me", r"..\..\x"])
def test_windows_home_itself_and_escapes_are_refused(fn, raw, windows_paths):
    with pytest.raises(Exception):
        fn(raw, home=_HOME)


@pytest.fixture()
def posix_paths(monkeypatch):
    import posixpath
    monkeypatch.setattr(os, "path", posixpath)
    monkeypatch.setattr(os, "sep", "/")


@pytest.mark.parametrize("fn", _FNS, ids=lambda f: f.__module__)
def test_posix_behaviour_is_unchanged(fn, posix_paths):
    assert [fn(r, home="/home/me") for r in
            ("/home/me/proj/x", "~/proj/x", "proj/x", "/srv/outside", "/srv/../home/me/q")] == \
        ["~/proj/x", "~/proj/x", "~/proj/x", "/srv/outside", "~/q"]
    with pytest.raises(Exception):
        fn("~\\a", home="/home/me")          # "\\" is a filename character on POSIX, not a separator
