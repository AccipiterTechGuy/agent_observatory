"""The registry's persisted transcript-path form, pinned for BOTH home shapes on every OS.

The provider lanes (codex, kimi, qwen, grok, opencode, hermes, antigravity) persist the bound
transcript through `_tilde` and read it back through `_untilde`. ONE form on every OS: ``~/`` +
the home-relative rest with forward slashes (claude's minted ``~/.claude/projects/…`` form) —
never the username, never the OS separator. Windows CI showed the old helper persisting
``~\\AppData\\…``; these tests swap the path module for ``ntpath`` and fake the home, so the
Windows shape is proven on Linux too. The session-dir patterns kimi and grok match held files
against are pinned the same way: psutil reports ``C:\\Users\\…`` there, which a ``^/`` literal
could never match.
"""
from __future__ import annotations

import ntpath
import os
import posixpath
import re

import pytest

from chat_history.adapters import _shared
from chat_history.adapters import grok, kimi

WIN_HOME = "C:\\Users\\alice"
SID = "019fffff-0000-7000-8000-0000000000aa"
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


@pytest.fixture
def windows_home(monkeypatch):
    monkeypatch.setattr(_shared, "_path", ntpath)
    monkeypatch.setenv("USERPROFILE", WIN_HOME)
    return WIN_HOME


@pytest.fixture
def posix_home(monkeypatch):
    monkeypatch.setattr(_shared, "_path", posixpath)
    monkeypatch.setenv("HOME", "/home/alice")
    return "/home/alice"


# ------------------------------------------------------------------ Windows-shaped home

@pytest.mark.parametrize("held, persisted", [
    (WIN_HOME + "\\.codex\\sessions\\2026\\08\\14\\rollout-x.jsonl",
     "~/.codex/sessions/2026/08/14/rollout-x.jsonl"),
    # glob over expanduser("~/.kimi-code/sessions") hands back MIXED separators on Windows
    (WIN_HOME + "/.kimi-code/sessions\\wd_x\\session_a\\agents\\main\\wire.jsonl",
     "~/.kimi-code/sessions/wd_x/session_a/agents/main/wire.jsonl"),
    # the Windows home match is case-insensitive, as the filesystem is
    ("c:\\users\\ALICE\\AppData\\Local\\Temp\\.hermes\\state.db",
     "~/AppData/Local/Temp/.hermes/state.db"),
])
def test_a_windows_path_under_the_home_persists_tilde_slash_forward_slashes(windows_home, held,
                                                                           persisted):
    assert _shared._tilde(held) == persisted
    assert "\\" not in persisted and "alice" not in persisted.lower()


@pytest.mark.parametrize("held", [
    "D:\\work\\.codex\\sessions\\rollout-x.jsonl",       # another drive
    WIN_HOME + "2\\.codex\\rollout-x.jsonl",             # a sibling user sharing the prefix
    WIN_HOME,                                            # the home itself
])
def test_a_windows_path_outside_the_home_persists_as_given(windows_home, held):
    assert _shared._tilde(held) == held


def test_the_windows_form_reads_back_native(windows_home):
    held = WIN_HOME + "\\.grok\\sessions\\%2Ftmp%2Fx\\" + SID + "\\chat_history.jsonl"
    assert _shared._untilde(_shared._tilde(held)) == held
    assert _shared._untilde("D:\\x\\y.jsonl") == "D:\\x\\y.jsonl"
    assert _shared._untilde("") == ""


# ------------------------------------------------------------------- POSIX home: unchanged

def test_a_posix_path_under_the_home_persists_exactly_as_before(posix_home):
    held = "/home/alice/.codex/sessions/2026/08/14/rollout-x.jsonl"
    assert _shared._tilde(held) == "~" + held[len(posix_home):]      # the shipped shape
    assert _shared._tilde("/home/alice2/.codex/x.jsonl") == "/home/alice2/.codex/x.jsonl"
    assert _shared._tilde("/tmp/pytest/x.jsonl") == "/tmp/pytest/x.jsonl"


def test_the_posix_form_reads_back_through_plain_expanduser(posix_home):
    for persisted in ("~/.codex/x.jsonl", "/tmp/pytest/x.jsonl", ""):
        assert _shared._untilde(persisted) == posixpath.expanduser(persisted)


def test_this_os_round_trips_a_path_under_its_own_home(monkeypatch, tmp_path):
    """No swap: the real OS path module, the home faked to the tmp tree on both spellings."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    held = str(tmp_path / ".qwen" / "projects" / "-tmp-x" / "chats" / (SID + ".jsonl"))
    persisted = _shared._tilde(held)
    assert persisted == "~/.qwen/projects/-tmp-x/chats/" + SID + ".jsonl"
    assert _shared._untilde(persisted) == held


# ------------------------------------------------------------- held session-dir patterns

_OLD_KIMI = re.compile(r"^(/.*/\.kimi-code/sessions/[^/]+/(session_[^/]+))(?:/|$)")
_OLD_GROK = re.compile(r"^(/.*/\.grok/sessions/[^/]+/(" + UUID + r"))(?:/|$)")
_POSIX_TARGETS = [
    "/home/a/.kimi-code/sessions/wd_x_1a2b/session_" + SID + "/agents/main/wire.jsonl",
    "/home/a/.kimi-code/sessions/wd_x_1a2b/session_" + SID,
    "/home/a/.kimi-code/sessions/wd_x_1a2b/session_" + SID + "/state.json.tmp.12.ab",
    "/home/a/.kimi/sessions/wd_x/" + SID + "/wire.jsonl",
    "/.kimi-code/sessions/wd/session_a",
    "/home/a/.grok/sessions/%2Ftmp%2Fx/" + SID + "/chat_history.jsonl",
    "/home/a/.grok/sessions/%2Ftmp%2Fx/" + SID + "/chat_history.jsonl.lock",
    "/home/a/.grok/sessions/%2Ftmp%2Fx/" + SID + "x/chat_history.jsonl",
    "/home/a/not-a-session/wire.jsonl",
    "C:/home/a/.kimi-code/sessions/wd/session_a/wire.jsonl",
    "relative/.grok/sessions/b/" + SID,
]


@pytest.mark.parametrize("target", _POSIX_TARGETS)
def test_the_posix_session_dir_patterns_match_what_the_shipped_literals_did(target):
    for new, old in ((_shared._held_dir_re((".kimi-code", "sessions"), "session_<N>+",
                                           posixpath), _OLD_KIMI),
                     (_shared._held_dir_re((".grok", "sessions"), UUID, posixpath), _OLD_GROK)):
        got, want = new.match(target), old.match(target)
        assert (got and got.groups()) == (want and want.groups()), (target, new.pattern)
    if os.sep == "/":                    # the shipped module constants ARE the POSIX build here
        assert kimi._SESSION_DIR_RE.pattern == _shared._held_dir_re(
            (".kimi-code", "sessions"), "session_<N>+", posixpath).pattern
        assert grok._SESSION_DIR_RE_GROK.pattern == _shared._held_dir_re(
            (".grok", "sessions"), UUID, posixpath).pattern


def test_the_windows_session_dir_patterns_match_psutil_targets():
    kimi_re = _shared._held_dir_re((".kimi-code", "sessions"), "session_<N>+", ntpath)
    sdir = WIN_HOME + "\\.kimi-code\\sessions\\wd_x_1a2b\\session_" + SID
    assert kimi_re.match(sdir + "\\agents\\main\\wire.jsonl").groups() == (sdir, "session_" + SID)
    assert kimi_re.match(sdir).group(1) == sdir
    assert kimi_re.match(WIN_HOME + "\\not-a-session\\wire.jsonl") is None
    assert kimi_re.match("\\\\server\\share\\.kimi-code\\sessions\\b\\session_a\\x").group(2) \
        == "session_a"
    grok_re = _shared._held_dir_re((".grok", "sessions"), UUID, ntpath)
    gdir = WIN_HOME + "\\.grok\\sessions\\%2Ftmp%2Fx\\" + SID
    assert grok_re.match(gdir + "\\chat_history.jsonl.lock").groups() == (gdir, SID)
    assert grok_re.match(gdir + "x\\chat_history.jsonl") is None
