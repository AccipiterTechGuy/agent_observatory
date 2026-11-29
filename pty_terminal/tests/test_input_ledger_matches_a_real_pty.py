"""The ledger's line editing, checked against a REAL pty instead of against a belief about one.

Ctrl-W has now been wrong twice in this file's history, both times because the rule was reasoned
about rather than measured, and both times in the direction that puts a machine's characters in the
operator's mouth:

  * matching only ``" "`` erased a machine's TAB-terminated word along with its authorship;
  * widening to a whitespace set fixed the tab and left the identical hole open for every
    separator that is not whitespace — ``\\xa0``, ``-``, ``.``, ``/``, ``\\x1f``.

The second fix was written with a test that asserted the wrong answer, so the suite agreed with it.
That is the failure mode this file exists to close: it does not encode what WERASE *should* do, it
asks the kernel. ``cat`` in canonical mode echoes the line the line discipline actually submitted,
so the child's answer is read back off its own pty and the ledger is required to match it exactly.

Cheap by construction: one short-lived ``/bin/cat`` per case, no daemon, no HTTP, no fixtures.
"""
from __future__ import annotations

import os
import pty
import select
import signal
import sys
import time

import pytest

from ptyd.input_ledger import DIRECT, InputLedger

# This file asks the RUNNING kernel what its line discipline submits and requires the ledger
# to agree. The ledger models Linux's N_TTY, which is what it was measured against. macOS's
# BSD tty edits differently (2026-11-11, macOS 14: 31 of these 48 cases disagree — Ctrl-W
# stops at different separators and several C0 bytes are echoed or eaten differently), so on
# macOS these cases report a real, OPEN product gap — the ledger's attribution of an edited
# line can differ from what a Mac pane actually received — not a broken test. Recorded as
# MAC-033 in docs/macos-install/ISSUES_AND_CHANGES.md; nothing here is weakened on Linux.
pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="measures Linux's N_TTY line discipline, which the input ledger models; "
           "macOS (BSD tty) parity is an OPEN gap — MAC-033")

#: Separator bytes placed between a machine's word and the operator's, one per case. The point of
#: the list is coverage of CLASSES, not of characters: ASCII whitespace, Unicode whitespace that
#: ``str.strip`` would also eat, a non-space punctuation separator, a C0 control, and the word
#: characters that must NOT stop the erase.
BOUNDARIES = [
    ("ascii-space", " "),
    ("tab", "\t"),
    ("nbsp", " "),
    ("em-space", " "),
    ("nel", ""),
    ("hyphen", "-"),
    ("dot", "."),
    ("slash", "/"),
    ("unit-separator", ""),
    ("underscore", "_"),
    ("digit", "5"),
    ("letter", "x"),
    ("nothing", ""),
]


def _real_pty_submits(prefix: bytes, typed: bytes, erase: bytes, then: bytes,
                      budget: float = 2.0) -> bytes:
    """The line ``/bin/cat`` actually received, with the kernel doing the line editing.

    ONE write, then a bounded select-driven read. The bytes need no spacing — writes to a single fd
    are already ordered and the line discipline consumes them in order — and the sleeps that used
    to separate them cost about a second per case, which put a ~50-case matrix over any sane
    timeout. Reading until the child echoes a line, rather than until a fixed nap elapses, also
    removes the flake that nap was hiding.
    """
    pid, fd = pty.fork()
    if pid == 0:                                             # pragma: no cover - child
        os.execv("/bin/cat", ["/bin/cat"])
    out = b""
    try:
        deadline = time.monotonic() + budget
        os.write(fd, prefix + typed + erase + then)
        idle_until = time.monotonic() + 0.25
        while time.monotonic() < deadline and len(out) < 60_000:
            ready, _, _ = select.select([fd], [], [], 0.03)
            if not ready:
                # Stop on a quiet pty rather than on a line count. REPRINT (0x12) emits an EXTRA
                # line before the one under test, so counting newlines truncated the read and the
                # answer came back empty — the measurement was broken, not the rule.
                #
                # But NEVER idle out before the child has said anything. Under load the fork+exec
                # can take longer than the idle window, and an empty read then looks exactly like
                # "the kernel ate the byte" — which is the assertion, so the test would fail for a
                # scheduling reason and pass on rerun. Observed once in review; a real-pty test
                # that flakes is worse than no test, because a flake is indistinguishable from the
                # defect it is meant to catch.
                if out and time.monotonic() >= idle_until:
                    break
                continue
            try:
                chunk = os.read(fd, 65536)
            except OSError:                                  # pty closed when the child exited
                break
            if not chunk:
                break
            out += chunk
            idle_until = time.monotonic() + 0.15
        lines = [ln for ln in out.replace(b"\r\n", b"\n").split(b"\n") if ln.strip()]
        return lines[-1] if lines else b""
    finally:
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, OSError):
            pass
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.waitpid(pid, 0)
        except (ChildProcessError, OSError):
            pass


def _ledger_submits(prefix: bytes, typed: bytes, erase: bytes, then: bytes):
    """The same three writes through the ledger. The machine's bytes carry no human source."""
    led, out = InputLedger(), []
    for chunk, src in ((prefix, None), (typed, DIRECT), (erase, DIRECT), (then, DIRECT)):
        msgs, *_state = led.assemble(chunk, src)
        out += led.commit(msgs, src)
    return out


@pytest.mark.parametrize("name,sep", BOUNDARIES, ids=[n for n, _ in BOUNDARIES])
def test_ctrl_w_erases_exactly_what_the_kernel_erases(name, sep):
    """The ledger's Ctrl-W must leave the same line the child's line discipline left.

    A machine writes ``machine<sep>``; the operator types ``draft``, presses Ctrl-W and types
    ``hello``. Whatever the kernel submits is the truth, and the ledger's recorded text has to be
    byte-identical to it — no set of separators to keep in step by hand.
    """
    prefix = ("machine" + sep).encode()
    child = _real_pty_submits(prefix, b"draft", b"\x17", b"hello\r")
    events = _ledger_submits(prefix, b"draft", b"\x17", b"hello\r")

    assert len(events) == 1, f"expected one submitted line, got {events}"
    assert events[0]["text"].encode() == child, (
        f"ledger and kernel disagree for {name!r}: "
        f"ledger={events[0]['text']!r} kernel={child.decode(errors='replace')!r}")


@pytest.mark.parametrize("name,sep", BOUNDARIES, ids=[n for n, _ in BOUNDARIES])
def test_a_surviving_machine_run_is_still_quarantined(name, sep):
    """The consequence that makes the parity matter.

    If the machine's characters survived Ctrl-W in the child, they are in what the operator
    submitted, and the turn is NOT theirs alone. If they did not survive, the turn is clean. Either
    way ``mixed`` must follow the text — that link is what stops a machine's words being quoted
    back as a person's.
    """
    prefix = ("machine" + sep).encode()
    child = _real_pty_submits(prefix, b"draft", b"\x17", b"hello\r")
    event = _ledger_submits(prefix, b"draft", b"\x17", b"hello\r")[0]

    machine_survived = child != b"hello"
    assert bool(event.get("mixed")) is machine_survived, (
        f"{name}: kernel submitted {child!r} but mixed={event.get('mixed')!r}")


def test_backspace_and_kill_line_also_match_the_kernel():
    """The other two erase keys, on the same footing — a cheap guard against fixing Ctrl-W alone."""
    for erase, label in ((b"\x7f", "backspace"), (b"\x15", "kill-line")):
        prefix = b"machine "
        child = _real_pty_submits(prefix, b"draft", erase, b"hello\r")
        events = _ledger_submits(prefix, b"draft", erase, b"hello\r")
        assert len(events) == 1, f"{label}: {events}"
        assert events[0]["text"].encode() == child, (
            f"{label}: ledger={events[0]['text']!r} kernel={child.decode(errors='replace')!r}")


# ---- the C0 range, measured ---------------------------------------------------------------
#
# The first version of this file probed ONE control byte (0x1f) and called the class covered. It
# was not: a machine leaving 0x12 (REPRINT) behind is EATEN by the line editor, so the ledger's
# "every unhandled control byte is literal" rule invented a separator the child never had, Ctrl-W
# stopped early, and the operator's own sentence came back as ``machine\x12hello`` — a genuine
# human turn quarantined as ``mixed`` and lost. Sampling a range is not covering it.
#
# Split by what a real pty actually does, not by what the bytes are named.
_C0_LITERAL = [0x00, 0x01, 0x02, 0x05, 0x06, 0x07, 0x0b, 0x0c, 0x0e, 0x0f, 0x10, 0x14,
               0x18, 0x19, 0x1d, 0x1e, 0x1f]
_C0_EATEN = [0x11, 0x12, 0x16]

#: 0x13 is STOP: it freezes terminal OUTPUT, so the echo this file reads never arrives and the byte
#: cannot be observed this way at all — measured, not assumed (a probe returns b""). The ledger
#: discards it with the rest of its class on the termios definition; it is listed here rather than
#: asserted, so the gap is visible instead of silently absent from the matrix.
_C0_UNOBSERVABLE = [0x13]

#: Deliberate divergences, each for a stated reason — listed so they are decisions, not gaps.
#: 0x03/0x1c/0x1a are signals (the ledger models ^C as abandoning the line, which is the point);
#: 0x0a/0x0d are the submit; 0x15/0x17/0x7f are the erase keys tested above; 0x08 is literal to the
#: kernel but backspace to every raw-mode CLI, and the CLIs are the child that matters; 0x09 is a
#: tab and already covered; 0x1b is ESC, modelled as escape sequences rather than text; 0x04 is EOF,
#: which the kernel submits on and the ledger holds — a missing turn, never an invented one.
_C0_DIVERGENT = {0x03, 0x04, 0x08, 0x09, 0x0a, 0x0d, 0x15, 0x17, 0x1a, 0x1b, 0x1c, 0x7f}


def test_the_c0_split_covers_the_whole_range():
    """No byte may sit outside the three lists — that silence is where 0x12 hid."""
    covered = set(_C0_LITERAL) | set(_C0_EATEN) | set(_C0_UNOBSERVABLE) | _C0_DIVERGENT
    assert covered >= set(range(0x00, 0x20)) | {0x7F}
    assert not (set(_C0_LITERAL) & set(_C0_EATEN))


@pytest.mark.parametrize("byte", _C0_LITERAL, ids=[f"0x{b:02x}" for b in _C0_LITERAL])
def test_a_control_byte_the_child_keeps_is_kept_here_too(byte):
    """It is in the line the child received, so it is a machine's contribution to that line."""
    prefix = b"machine" + bytes([byte])
    child = _real_pty_submits(prefix, b"draft", b"\x17", b"hello\r")
    event = _ledger_submits(prefix, b"draft", b"\x17", b"hello\r")[0]
    assert event["text"].encode() == child
    assert event.get("mixed") is True, "the machine's byte survived, so the turn is not clean"


@pytest.mark.parametrize("byte", _C0_EATEN, ids=[f"0x{b:02x}" for b in _C0_EATEN])
def test_a_control_byte_the_child_eats_never_enters_the_line(byte):
    """Codex's finding. The child never had it, so neither may we — otherwise Ctrl-W stops on a
    character that does not exist and the operator's clean turn is quarantined and thrown away."""
    prefix = b"machine" + bytes([byte])
    child = _real_pty_submits(prefix, b"draft", b"\x17", b"hello\r")
    event = _ledger_submits(prefix, b"draft", b"\x17", b"hello\r")[0]
    assert child == b"hello", f"expected the kernel to eat 0x{byte:02x}, got {child!r}"
    assert event["text"] == "hello"
    assert "mixed" not in event, "a genuine human turn must not be quarantined"
