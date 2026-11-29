"""
The write path (long messages must arrive WHOLE) + the snapshot render guard.

Two production defects, both silent, both fixed here:

  1. PtySession.write() did ONE os.write() to the PTY master, ignored the return
     value and swallowed OSError. A PTY master's kernel buffer is ~4 KB-ish and
     drains only as fast as the child reads, so a long message into a busy agent
     lost its TAIL (partial write) or the WHOLE message (EAGAIN) with no trace.
     Operators saw prompts "eaten". Fixed with a drain loop + honest counts.

  2. daemon._render_screen crashed with IndexError on an empty pyte cell, so
     EVERY render=screen snapshot of the affected pane 500'd (6,984 tracebacks,
     run 2026-07-12_0005: no pane tail -> no liveness -> the run blocked).

Each test first shows the OLD behaviour actually failing on the same input, so the
assertions can't pass vacuously.

Run: ./.venv/bin/python tests/test_write_drain.py   (or via pytest)
"""
import asyncio
import fcntl
import logging
import os
import signal
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from ptyd.session import PtySession  # noqa: E402
from ptyd import daemon  # noqa: E402

F_SETPIPE_SZ = 1031          # Linux; minimum (and what we ask for) is one page
TINY = 4096

#: `_tiny_pipe()` shrinks a pipe to one page with F_SETPIPE_SZ — a Linux-only fcntl. macOS has
#: no way to shrink a pipe (the call fails with EBADF), so the tests built on it cannot run
#: there (MAC-021). The cross-platform drained-write check is
#: tests/test_platform_acceptance.py, which runs on macOS against a real PTY.
try:
    import pytest  # noqa: E402
except ImportError:                 # run as a plain script (run_tests.sh) without pytest
    def needs_a_one_page_pipe(test):
        return test
else:
    needs_a_one_page_pipe = pytest.mark.skipif(
        not sys.platform.startswith("linux"),
        reason="Linux-only: needs fcntl F_SETPIPE_SZ to shrink a pipe to one page "
               "(macOS drained-write coverage: tests/test_platform_acceptance.py)")
BIG = b"".join(b"LINE-%05d-abcdefghijklmnopqrstuvwxyz\n" % i for i in range(600))  # ~21 KB


def _tiny_pipe():
    """A non-blocking write fd whose buffer is ONE page — a PTY master's worst case."""
    r, w = os.pipe()
    fcntl.fcntl(w, F_SETPIPE_SZ, TINY)
    flags = fcntl.fcntl(w, fcntl.F_GETFL)
    fcntl.fcntl(w, fcntl.F_SETFL, flags | os.O_NONBLOCK)
    return r, w


def _session_on(fd):
    """A PtySession wired to `fd` — no child, just the write path under test."""
    sess = PtySession("t-write", ["/bin/true"], os.getcwd())
    sess.master_fd = fd
    return sess


def _drain_reader(rfd, stop, chunk=1024, delay=0.01, sink=None):
    """A deliberately SLOW reader: forces short writes + EAGAIN on the writer."""
    def run():
        while not stop.is_set():
            try:
                b = os.read(rfd, chunk)
            except OSError:
                return
            if not b:
                return
            if sink is not None:
                sink.append(b)
            time.sleep(delay)
    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


class _CaptureWarnings(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.records = []

    def emit(self, record):
        self.records.append(record.getMessage())


# ---- 1. the drain: partial writes ------------------------------------------

@needs_a_one_page_pipe
def test_single_write_is_short_the_bug_is_real():
    """The premise. One os.write() of a 21 KB message into a 4 KB buffer places
    only a fraction — that missing tail is what the old write() threw away."""
    r, w = _tiny_pipe()
    try:
        n = os.write(w, BIG)
        assert n < len(BIG), f"pipe took all {n} bytes — the test's premise is void"
        assert n <= TINY, n
    finally:
        os.close(r), os.close(w)


@needs_a_one_page_pipe
def test_partial_write_drains_completely():
    """Same 21 KB into the same 4 KB buffer, with a slow reader: the drain loop must
    place EVERY byte, in order, and say so."""
    r, w = _tiny_pipe()
    stop = threading.Event()
    got = []
    _drain_reader(r, stop, sink=got)
    try:
        sess = _session_on(w)
        res = sess.write(BIG)
        assert res["complete"] is True, res
        assert res["written"] == len(BIG), res
        assert res["dropped"] == 0, res
        time.sleep(0.3)
        stop.set()
        time.sleep(0.05)
        assert b"".join(got) == BIG, "bytes arrived truncated or out of order"
    finally:
        stop.set()
        os.close(r), os.close(w)


@needs_a_one_page_pipe
def test_eagain_storm_then_completes():
    """The busy-agent case: the buffer is FULL and nobody is reading (os.write raises
    EAGAIN). The old code dropped the whole message here. The drain must wait for the
    child to catch up, then finish."""
    r, w = _tiny_pipe()
    os.write(w, b"x" * TINY)                     # buffer pinned full up front
    try:
        os.write(w, b"y")
        raise AssertionError("pipe accepted more — buffer is not actually full")
    except BlockingIOError:
        pass                                      # EAGAIN, exactly as a busy PTY does

    stop = threading.Event()
    got = []
    sess = _session_on(w)

    def late_reader():
        time.sleep(0.5)                           # the child stays busy for half a second
        _drain_reader(r, stop, chunk=2048, delay=0.005, sink=got)

    threading.Thread(target=late_reader, daemon=True).start()
    try:
        t0 = time.monotonic()
        res = sess.write(BIG)
        assert res["complete"] is True, res
        assert res["written"] == len(BIG), res
        assert time.monotonic() - t0 >= 0.4, "did not actually wait out the EAGAIN storm"
        time.sleep(0.4)
        stop.set()
        assert BIG in b"".join(got).replace(b"x" * TINY, b"", 1), "message did not arrive whole"
    finally:
        stop.set()
        os.close(r), os.close(w)


@needs_a_one_page_pipe
def test_deadline_exceeded_reports_honest_drop():
    """A child that NEVER reads. We can't place the message — so we must say we
    didn't: honest counts + one WARNING. Never a silent pass."""
    r, w = _tiny_pipe()
    cap = _CaptureWarnings()
    lg = logging.getLogger("ptyd.session")
    lg.addHandler(cap)
    try:
        sess = _session_on(w)
        t0 = time.monotonic()
        res = sess.write(BIG, deadline=0.5)       # nobody is draining `r`
        elapsed = time.monotonic() - t0
        assert res["complete"] is False, res
        assert res["dropped"] > 0, res
        assert res["written"] + res["dropped"] == len(BIG), res
        assert 0.4 <= elapsed < 3.0, elapsed      # honoured the deadline, didn't hang
        assert any("WRITE DROPPED" in m for m in cap.records), cap.records
    finally:
        lg.removeHandler(cap)
        os.close(r), os.close(w)


@needs_a_one_page_pipe
def test_write_on_dead_session_is_reported_not_raised():
    """Writing to a session whose child is gone: no exception, honest dropped count."""
    sess = PtySession("t-dead", ["/bin/true"], os.getcwd())
    sess.master_fd = None
    res = sess.write(b"hello")
    assert res == {"written": 0, "dropped": 5, "complete": False}, res

    r, w = _tiny_pipe()
    os.close(r)                                    # reader end gone -> EPIPE on write
    try:
        sess2 = _session_on(w)
        res2 = sess2.write(b"hello", deadline=1.0)
        assert res2["complete"] is False and res2["dropped"] == 5, res2
    finally:
        os.close(w)


def test_empty_write_is_a_noop():
    sess = _session_on(-1)
    assert sess.write(b"") == {"written": 0, "dropped": 0, "complete": True}


# ---- 2. the async seam: the loop must keep breathing -------------------------

@needs_a_one_page_pipe
def test_async_drain_never_stalls_the_event_loop():
    """write_async must NOT block the loop while a busy child catches up — the daemon
    still has to serve every other pane (that's what turned a slow write into a dead
    daemon). A ticker coroutine must keep running throughout the drain."""
    async def scenario():
        r, w = _tiny_pipe()
        os.write(w, b"x" * TINY)                  # start full: the drain must wait
        stop = threading.Event()
        ticks = 0

        async def ticker():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.01)
                ticks += 1

        tick_task = asyncio.ensure_future(ticker())
        try:
            def late_reader():
                time.sleep(0.4)
                _drain_reader(r, stop, chunk=2048, delay=0.005)
            threading.Thread(target=late_reader, daemon=True).start()

            sess = _session_on(w)
            res = await sess.write_async(BIG)
            assert res["complete"] is True, res
            assert ticks > 10, f"the event loop was starved during the drain (ticks={ticks})"
        finally:
            tick_task.cancel()
            stop.set()
            os.close(r), os.close(w)

    asyncio.new_event_loop().run_until_complete(scenario())


@needs_a_one_page_pipe
def test_async_writes_serialise_the_two_write_pane_note_contract():
    """The house contract: a pane note is TWO writes — the text, then a bare \\r. If a
    concurrent Enter overtakes (or interleaves with) its own text, the agent submits a
    truncated prompt. Overlapping write_async calls must stay strictly ordered."""
    async def scenario():
        r, w = _tiny_pipe()
        stop = threading.Event()
        got = []
        _drain_reader(r, stop, chunk=512, delay=0.004, sink=got)
        try:
            sess = _session_on(w)
            # Both issued before the first can finish (the text alone is 5x the buffer).
            t_text = asyncio.ensure_future(sess.write_async(BIG))
            t_enter = asyncio.ensure_future(sess.write_async(b"\r"))
            r1, r2 = await asyncio.gather(t_text, t_enter)
            assert r1["complete"] and r2["complete"], (r1, r2)
            await asyncio.sleep(0.5)
            stop.set()
            await asyncio.sleep(0.05)
            assert b"".join(got) == BIG + b"\r", "the \\r overtook or split the text"
        finally:
            stop.set()
            os.close(r), os.close(w)

    asyncio.new_event_loop().run_until_complete(scenario())


# ---- 3. a REAL pty, a REAL busy child ---------------------------------------

def test_real_pty_busy_child_receives_every_byte():
    """End to end over an actual PTY master: the child is asleep (busy, not reading)
    when the message arrives, so the kernel buffer fills and the write EAGAINs — the
    exact production shape. Every byte must still land."""
    out = f"/tmp/ptyd-write-drain-{os.getpid()}.bin"
    payload = BIG                                  # ~21 KB
    n = len(payload)
    script = (
        f"stty raw -echo; echo READY; sleep 1.0; head -c {n} > {out}; echo DONE"
    )
    loop = asyncio.new_event_loop()
    sess = PtySession("t-real-pty", ["/bin/bash", "--norc", "-c", script], os.getcwd())
    sess.start()
    sess.attach_reader(loop)
    try:
        loop.run_until_complete(asyncio.sleep(0.5))       # let stty raw + READY happen
        assert b"READY" in sess.snapshot(), sess.snapshot()[-200:]

        res = sess.write(payload, deadline=10)            # child is mid-sleep: buffer fills
        assert res["complete"] is True, res
        assert res["written"] == n, res

        for _ in range(60):                                # let the child drain + write out
            loop.run_until_complete(asyncio.sleep(0.1))
            if b"DONE" in sess.snapshot():
                break
        got = open(out, "rb").read()
        assert len(got) == n, f"child got {len(got)} of {n} bytes"
        assert got == payload, "child received corrupted/reordered bytes"
    finally:
        sess.kill(signal.SIGKILL)
        time.sleep(0.1)
        sess.reap()
        loop.close()
        if os.path.exists(out):
            os.unlink(out)


# ---- 4. the snapshot render guard -------------------------------------------

def _wide_char_stub_bytes() -> bytes:
    """Real bytes that leave an ORPHANED wide-char stub in pyte's buffer: a wide char
    writes its glyph at x and an EMPTY cell at x+1; overwriting the LEAD cell with a
    narrow one (any repainting TUI does this) strands the empty cell, and pyte's
    display does char[0] on it -> IndexError."""
    return "漢字".encode() + b"\x1b[1;1H" + b"A"


def test_pyte_display_really_does_crash_the_bug_is_real():
    """The premise: without the guard, these bytes 500 the snapshot endpoint."""
    import pyte
    screen = pyte.Screen(20, 3)
    pyte.ByteStream(screen).feed(_wide_char_stub_bytes())
    try:
        _ = screen.display
        raise AssertionError("pyte no longer crashes here — this guard is now vacuous")
    except IndexError:
        pass


def test_render_screen_survives_orphaned_wide_char_stub():
    """The fix: the same bytes render instead of raising. The empty cell becomes a
    space and the rest of the screen is intact."""
    text = daemon._render_screen(_wide_char_stub_bytes(), 20, 3)
    assert isinstance(text, str)
    assert "A" in text, repr(text)
    assert "字" in text, repr(text)               # the untouched wide char still renders


def test_render_screen_survives_poked_empty_cell():
    """Belt and braces (the card's ask): poke an empty-string char straight into a
    buffer cell — the snapshot still renders."""
    import pyte
    screen = pyte.Screen(10, 2)
    pyte.ByteStream(screen).feed(b"hello")
    cell = screen.buffer[0][2]
    screen.buffer[0][2] = cell._replace(data="")   # the poisoned cell
    try:
        _ = screen.display
        raise AssertionError("expected pyte to raise on the empty cell")
    except IndexError:
        pass
    lines = daemon._display_lines(screen)
    assert lines[0].startswith("he l"), repr(lines[0])   # 'l' replaced by a space
    assert len(lines) == 2


def test_render_guard_warns_once_not_per_request():
    """The incident was 6,984 tracebacks in the log. One warning, then silence."""
    cap = _CaptureWarnings()
    lg = logging.getLogger("ptyd.daemon")
    lg.addHandler(cap)
    daemon._render_warned = False
    try:
        for _ in range(50):
            assert daemon._render_screen(_wide_char_stub_bytes(), 20, 3)
        hits = [m for m in cap.records if "empty char cell" in m]
        assert len(hits) == 1, f"expected exactly ONE warning, got {len(hits)}"
    finally:
        lg.removeHandler(cap)


def test_render_screen_normal_output_unchanged():
    """The guard must not perturb the ordinary path."""
    raw = b"hello\r\nworld\r\n"
    assert daemon._render_screen(raw, 20, 3) == "hello\nworld"


# ---- 5. a slow render never freezes the loop ---------------------------------

class _FakeSess:
    id = "s1"
    cols, rows = 20, 3

    def __init__(self):
        self._cache = {}

    def ring_seq(self):
        return 7

    def snapshot(self):
        return b"hello\r\nworld\r\n"

    def render_cache_get(self, mode, cols, rows, seq):
        v = self._cache.get(mode)
        return v[1] if v is not None and v[0] == (seq, cols, rows) else None

    def render_cache_put(self, mode, cols, rows, seq, text):
        self._cache[mode] = ((seq, cols, rows), text)


def test_slow_render_runs_off_loop_and_concurrent_polls_share_it():
    """2026-10-24: a claude pane's spinner missed the render cache on every poll and each
    0.3-0.7 s pyte parse ran ON the event loop, stalling /sessions for every caller. The
    parse now runs on the worker pool, and N concurrent polls of one seq parse ONCE."""
    calls = []
    real = daemon._render_screen

    def slow(raw, cols, rows):
        calls.append(1)
        time.sleep(0.4)
        return real(raw, cols, rows)

    async def run():
        sess = _FakeSess()
        ticks = 0

        async def heartbeat():          # stands in for every other request on the loop
            nonlocal ticks
            while True:
                await asyncio.sleep(0.01)
                ticks += 1

        hb = asyncio.ensure_future(heartbeat())
        texts = await asyncio.gather(*(daemon._rendered(sess, "screen") for _ in range(5)))
        hb.cancel()
        assert texts == ["hello\nworld"] * 5, texts
        assert len(calls) == 1, f"5 concurrent polls of one seq must share ONE parse, got {len(calls)}"
        assert ticks >= 15, f"the loop froze during the render (only {ticks} heartbeat ticks)"
        assert daemon._render_inflight == {}
        assert await daemon._rendered(sess, "screen") == "hello\nworld"   # now a cache hit
        assert len(calls) == 1

    daemon._render_screen = slow
    try:
        asyncio.run(run())
    finally:
        daemon._render_screen = real


if __name__ == "__main__":
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print("ok:", fn.__name__)
    print("ALL WRITE-DRAIN + RENDER-GUARD TESTS PASSED")
