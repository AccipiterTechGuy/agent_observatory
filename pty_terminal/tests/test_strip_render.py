"""``render=strip`` — ptyd's ANSI stripper (``ptyd.daemon._strip_ansi``).

WHY THIS FILE EXISTS. An audit measured the ring captures a corpus collection writes and found
one opening with

    [>0q[>4;1m

— CSI sequences with the ESC byte removed and the body left in the "clean" text. The parameter
class was ``[0-9;?]``, which omits four of the sixteen bytes ECMA-48 allows there (``:``, ``<``,
``=``, ``>``). A private-parameter sequence therefore failed the CSI branch, the lone ESC was
eaten by the control-character branch underneath it, and the rest survived as visible junk.

Five of the seven CLIs emit these at boot — terminal-identity and modifyOtherKeys queries —
6 to 24 orphans per capture. Small, and wrong in the way that matters: this render is what every
scrollback reader in the suite consumes, and it was silently inventing text nobody typed.

The other half of that audit is NOT this file's subject and is recorded so it is not confused
with it: opencode's ring carries no newlines at all, which no stripper can fix because the bytes
never had any. See ``agent_observatory/scripts/cli_shape_rig.py`` and its ring-shape check.
"""
from __future__ import annotations

import pytest

from ptyd.daemon import _strip_ansi

#: Verbatim from the head of a real opencode ring capture (2026-08-06 sweep).
OPENCODE_BOOT = b"\x1b[>0q\x1b[>4;1m"


@pytest.mark.parametrize("raw,why", [
    (OPENCODE_BOOT, "THE DEFECT, verbatim: `[>0q[>4;1m` was left in a captured ring"),
    (b"\x1b[>4;2m", "modifyOtherKeys, the other half of that pair"),
    (b"\x1b[<1A", "SGR-mouse private parameter"),
    (b"\x1b[=3h", "= introduces a private mode set"),
    (b"\x1b[:1m", "colon is a parameter byte too (SGR sub-parameters)"),
    (b"\x1b[?2004h", "bracketed paste — the one shape the old class DID cover"),
    (b"\x1b[38;2;255;128;0m", "a plain SGR must keep working"),
    (b"\x1b[0m", "the commonest sequence of all"),
    (b"\x1b[2J", "erase display"),
    (b"\x1b[1;1H", "cursor position"),
    (b"\x1b[?1049h", "alt screen in"),
    (b"\x1b[ q", "an intermediate byte before the final"),
])
def test_a_control_sequence_leaves_nothing_behind(raw, why):
    assert _strip_ansi(raw) == "", f"{why}: left {_strip_ansi(raw)!r}"


def test_the_sequence_that_was_actually_found_in_a_capture():
    """The whole line, as it appeared, with real text after it."""
    out = _strip_ansi(OPENCODE_BOOT + b"opencode ready\n")
    assert out == "opencode ready\n", f"got {out!r}"
    assert "[>" not in out, "an orphaned CSI body survived into the clean text"


@pytest.mark.parametrize("raw,kept", [
    (b"plain text", "plain text"),
    (b"tabs\tand\nnewlines\r\n", "tabs\tand\nnewlines\r\n"),
    (b"\x1b[32mgreen\x1b[0m text", "green text"),
    (b"\x1b]0;a title\x07after", "after"),
    (b"\x1bPsomething\x1b\\after", "after"),
    (b"a\x00b\x07c", "abc"),
])
def test_what_the_stripper_must_not_touch(raw, kept):
    """\\t, \\n and \\r are the whole point of this render — they are the line structure a
    scrollback reader has left after the escapes are gone."""
    assert _strip_ansi(raw) == kept


def test_a_lone_ESC_is_still_removed():
    """The control-character branch that masked the defect is still wanted: an ESC that starts
    nothing must not reach the text either."""
    assert _strip_ansi(b"a\x1bb") == "ab"


def test_invalid_utf8_does_not_raise():
    assert _strip_ansi(b"\xff\xfe ok") == "�� ok"
