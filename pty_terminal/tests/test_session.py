"""
Unit tests for PtySession: spawn / write / resize / kill / reap, ring-buffer
bounds, zombie reaping. Run with: ./.venv/bin/python -m pytest tests/ -q
(or the bundled run_tests.py which needs no pytest).
"""
import asyncio
import os
import signal
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from ptyd.session import PtySession  # noqa: E402


def _drain(loop, sess, seconds=1.0):
    """Pump the event loop, feeding the session's reader, for a bit."""
    sess.attach_reader(loop)
    loop.run_until_complete(asyncio.sleep(seconds))


def test_spawn_echo_and_capture():
    loop = asyncio.new_event_loop()
    sess = PtySession("t1", ["/bin/bash", "--norc", "-i"], os.getcwd(), cols=80, rows=24)
    sess.start()
    assert sess.pid and sess.master_fd is not None
    sess.write(b"echo hello-pty\n")
    _drain(loop, sess, 0.8)
    out = sess.snapshot()
    assert b"hello-pty" in out, out[-200:]
    sess.kill(signal.SIGKILL)
    time.sleep(0.1)
    assert sess.reap() is True
    assert not sess.alive
    loop.close()


def test_resize():
    loop = asyncio.new_event_loop()
    sess = PtySession("t2", ["/bin/bash", "--norc", "-i"], os.getcwd(), cols=80, rows=24)
    sess.start()
    sess.resize(120, 40)
    assert sess.cols == 120 and sess.rows == 40
    # Ask the shell what it thinks its size is.
    sess.write(b"echo COLS=$(tput cols) ROWS=$(tput lines)\n")
    _drain(loop, sess, 0.8)
    out = sess.snapshot()
    assert b"COLS=120" in out and b"ROWS=40" in out, out[-200:]
    sess.kill(signal.SIGKILL); time.sleep(0.1); sess.reap()
    loop.close()


def test_ring_buffer_is_bounded():
    loop = asyncio.new_event_loop()
    # Tiny 4 KB ring; emit far more and confirm it never exceeds the cap.
    sess = PtySession("t3", ["/bin/bash", "--norc", "-i"], os.getcwd(),
                      ring_bytes=4096)
    sess.start()
    sess.write(b"for i in $(seq 1 5000); do echo LINE_$i_XXXXXXXXXXXXXXXX; done\n")
    _drain(loop, sess, 1.5)
    snap = sess.snapshot()
    assert len(snap) <= 4096, len(snap)
    # Keep-newest: the tail should contain late lines, not line 1.
    assert b"LINE_1_" not in snap
    sess.kill(signal.SIGKILL); time.sleep(0.1); sess.reap()
    loop.close()


def test_kill_and_reap_no_zombie():
    loop = asyncio.new_event_loop()
    sess = PtySession("t4", ["/bin/sleep", "30"], os.getcwd())
    sess.start()
    pid = sess.pid
    sess.kill(signal.SIGTERM)
    # Reap within a short window.
    ok = False
    for _ in range(30):
        time.sleep(0.05)
        if sess.reap():
            ok = True
            break
    assert ok and not sess.alive
    # The pid must be unwaitable now (reaped) — proves no zombie left.
    try:
        os.kill(pid, 0)
        still = True
    except ProcessLookupError:
        still = False
    assert not still
    loop.close()


def test_exec_failure_sets_exit():
    loop = asyncio.new_event_loop()
    sess = PtySession("t5", ["/nonexistent/binary-xyz"], os.getcwd())
    sess.start()
    _drain(loop, sess, 0.5)
    for _ in range(20):
        if sess.reap():
            break
        time.sleep(0.05)
    assert not sess.alive
    assert sess.exit_code == 127
    loop.close()


def test_reap_stale_subscribers():
    # Regression for the daemon /attach leak: an orphaned subscriber queue (dead
    # consumer) stays full forever and _broadcast keeps feeding it. reap must drop
    # the full one and leave the live (drained) one. No PTY needed — pure set logic.
    sess = PtySession("t6", ["/bin/sleep", "60"], os.getcwd())
    live_q = sess.subscribe()
    orphan_q = sess.subscribe()
    while not orphan_q.full():  # simulate a dead consumer: queue pinned full
        orphan_q.put_nowait(b"x")
    assert sess.info()["subscribers"] == 2
    dropped = sess.reap_stale_subscribers()
    assert dropped == 1, dropped
    assert sess.info()["subscribers"] == 1
    assert live_q in sess._subscribers and orphan_q not in sess._subscribers


def test_render_cache_invalidates_on_output_and_resize():
    # The board poller renders every session each tick; caching the render by output
    # sequence makes polling an idle session free (was pegging the daemon at 100% CPU).
    sess = PtySession("t7", ["/bin/sleep", "60"], os.getcwd())
    seq0 = sess.ring_seq()
    assert sess.render_cache_get("screen", 80, 24, seq0) is None  # cold
    sess.render_cache_put("screen", 80, 24, seq0, "HELLO")
    assert sess.render_cache_get("screen", 80, 24, seq0) == "HELLO"  # hit
    sess._append_ring(b"x")  # new output bumps the seq -> the caller's next poll
    seq1 = sess.ring_seq()   # passes seq1 (current) and misses the seq0 entry
    assert seq1 != seq0
    assert sess.render_cache_get("screen", 80, 24, seq1) is None
    # geometry is part of the key: a resize invalidates even at the same seq
    sess.render_cache_put("screen", 80, 24, seq1, "A")
    assert sess.render_cache_get("screen", 100, 24, seq1) is None
    assert sess.render_cache_get("screen", 80, 24, seq1) == "A"


def test_reap_from_executor_thread_deregisters_cleanly():
    """2026-06-11 disk-fill hardening: DELETE ?force=1 reaps in an executor thread
    (asyncio.to_thread -> manager.remove). The deregister+close must hop to the loop
    IN ORDER — no stale registration left behind (pre-fix that crash-looped
    _on_readable's AssertionError at ~4.4 MB/s into the daemon log until /home hit
    100%), and no closed-fd window for a concurrent spawn to reuse the number."""
    import threading
    loop = asyncio.new_event_loop()
    captured = []
    loop.set_exception_handler(lambda l, ctx: captured.append(ctx))
    sess = PtySession("t-reap-thread", ["/bin/bash", "--norc", "-i"], os.getcwd(),
                      cols=80, rows=24)
    sess.start()
    fd = sess.master_fd
    _drain(loop, sess, 0.3)
    sess.kill(signal.SIGKILL)
    time.sleep(0.1)
    done = []
    t = threading.Thread(target=lambda: done.append(sess.reap()))
    t.start(); t.join()
    assert done == [True]
    assert sess.master_fd is None and not sess.alive
    loop.run_until_complete(asyncio.sleep(0.3))   # run the handed-over cleanup
    assert sess._reader_added is False
    # the registration is GONE: removing again finds nothing registered
    assert loop.remove_reader(fd) is False
    # and the loop never logged a callback exception (the incident signature)
    assert not captured, captured
    loop.close()


def test_reap_on_loop_without_eof_no_stale_callback():
    """Pruner-style reap (manager._sweep) on the loop thread, before the EOF event
    was processed: the reader must be deregistered inline, fd closed, no stray
    'Exception in callback' ever reaching the loop's exception handler."""
    loop = asyncio.new_event_loop()
    captured = []
    loop.set_exception_handler(lambda l, ctx: captured.append(ctx))
    sess = PtySession("t-reap-loop", ["/bin/bash", "--norc", "-i"], os.getcwd(),
                      cols=80, rows=24)
    sess.start()
    fd = sess.master_fd
    _drain(loop, sess, 0.3)
    sess.kill(signal.SIGKILL)
    time.sleep(0.1)

    async def _do_reap():
        return sess.reap()

    assert loop.run_until_complete(_do_reap()) is True
    loop.run_until_complete(asyncio.sleep(0.2))
    assert sess.master_fd is None and sess._reader_added is False
    assert loop.remove_reader(fd) is False
    assert not captured, captured
    loop.close()


if __name__ == "__main__":
    # Allow `python tests/test_session.py` without pytest.
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    for fn in fns:
        fn()
        print("ok:", fn.__name__)
    print("ALL SESSION TESTS PASSED")
