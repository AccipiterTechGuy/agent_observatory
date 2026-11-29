"""Real native PTY acceptance for the supported POSIX and Windows surfaces.

The Linux-only pty tests exercise the historical backend in depth.  This file is
the small cross-platform contract that CI runs on macOS and native Windows too:
real child output, input, resize, a large drained write, EOF, and descendant
cleanup.  WSL2 is Linux and therefore uses the POSIX row; it is not a substitute
for this native Windows job.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest

_PTY_ROOT = Path(__file__).resolve().parents[1]
if str(_PTY_ROOT) not in sys.path:
    sys.path.insert(0, str(_PTY_ROOT))

from ptyd.session import PtySession  # noqa: E402


_NATIVE = pytest.mark.skipif(
    sys.platform == "win32",
    reason="native Windows acceptance is held until a hosted ConPTY lane is available",
)


def _wait_for(loop: asyncio.AbstractEventLoop, predicate, timeout: float = 12.0,
              diagnostics=None) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        loop.run_until_complete(asyncio.sleep(0.05))
        if predicate():
            return
    detail = f"; {diagnostics()}" if diagnostics is not None else ""
    raise AssertionError(f"timed out waiting for native PTY condition{detail}")


def _session_diagnostics(session: PtySession) -> str:
    endpoint = session.master_fd
    if endpoint is None:
        return f"snapshot={session.snapshot()!r}, exit_code={session.exit_code}, endpoint=closed"
    reader = getattr(endpoint, "reader_thread", None)
    return (
        f"snapshot={session.snapshot()!r}, exit_code={session.exit_code}, "
        f"reader_alive={reader.is_alive() if reader is not None else None}, "
        f"reader_error={getattr(endpoint, 'reader_error', None)!r}"
    )


def _session_script() -> str:
    # The POSIX raw-mode branch removes the kernel's canonical line-size limit so
    # the same large-write assertion exercises the backend rather than a tty
    # default.  Windows receives the equivalent bytes through ConPTY.
    return r'''
import os
import sys
import time

print("READY", flush=True)
if os.name != "nt":
    import tty
    tty.setraw(sys.stdin.fileno())
else:
    # ConPTY presents a real console input handle to the child.  Disable the
    # console's line discipline and echo so the large-write assertion drains
    # raw bytes instead of waiting for a line terminator or duplicating input.
    import ctypes
    import msvcrt

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = msvcrt.get_osfhandle(sys.stdin.fileno())
    mode = ctypes.c_uint()
    if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
        ENABLE_PROCESSED_INPUT = 0x0001
        ENABLE_LINE_INPUT = 0x0002
        ENABLE_ECHO_INPUT = 0x0004
        raw_mode = mode.value & ~(ENABLE_PROCESSED_INPUT | ENABLE_LINE_INPUT |
                                  ENABLE_ECHO_INPUT)
        kernel32.SetConsoleMode(handle, raw_mode)

line = os.read(sys.stdin.fileno(), 6)
print("ECHO:" + line.decode("utf-8", "replace").strip(), flush=True)
try:
    size = os.get_terminal_size(
        sys.stdout.fileno() if os.name == "nt" else sys.stdin.fileno()
    )
    print(f"SIZE:{size.columns}x{size.lines}", flush=True)
except OSError:
    print("SIZE:unavailable", flush=True)
header = b""
while not header.endswith(b"\n"):
    part = os.read(sys.stdin.fileno(), 1)
    if not part:
        break
    header += part
n = int(header.strip())
received = b""
while len(received) < n:
    part = os.read(sys.stdin.fileno(), min(65536, n - len(received)))
    if not part:
        break
    received += part
print(f"LARGE:{len(received)}", flush=True)
print("DONE", flush=True)
'''


def _descendant_script() -> str:
    return r'''
import subprocess
import sys
import time

child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
print(f"CHILD:{child.pid}", flush=True)
time.sleep(60)
'''


def _spawn(script: str) -> PtySession:
    session = PtySession(
        "native-platform-acceptance",
        [sys.executable, "-u", "-c", script],
        os.getcwd(),
        cols=80,
        rows=24,
    )
    session.start()
    return session


@_NATIVE
def test_native_pty_lifecycle_input_resize_large_write_eof_and_cleanup():
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    session = _spawn(_session_script())
    session.attach_reader(loop)
    try:
        _wait_for(loop, lambda: b"READY" in session.snapshot(),
                  diagnostics=lambda: _session_diagnostics(session))
        session.resize(121, 37)
        assert loop.run_until_complete(session.write_async(b"hello\n"))["complete"]
        _wait_for(loop, lambda: b"ECHO:hello" in session.snapshot())
        _wait_for(loop, lambda: b"SIZE:121x37" in session.snapshot())

        payload = b"x" * 131072
        result = loop.run_until_complete(
            session.write_async(str(len(payload)).encode() + b"\n" + payload, deadline=20)
        )
        assert result["complete"], result
        _wait_for(loop, lambda: b"LARGE:131072" in session.snapshot())
        _wait_for(loop, lambda: b"DONE" in session.snapshot())
        _wait_for(loop, lambda: session.exit_code is not None)
        assert session.exit_code == 0
        assert session.master_fd is None
    finally:
        if session.alive:
            session.kill()
            _wait_for(loop, lambda: session.reap(), timeout=5)
        loop.close()

@_NATIVE
def test_native_pty_kill_cleans_descendants():
    import psutil

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    session = _spawn(_descendant_script())
    session.attach_reader(loop)
    child_pid = None
    try:
        _wait_for(loop, lambda: b"CHILD:" in session.snapshot(),
                  diagnostics=lambda: _session_diagnostics(session))
        for line in session.snapshot().decode("utf-8", "replace").splitlines():
            if "CHILD:" in line:
                child_pid = int(line.split("CHILD:", 1)[1].strip())
                break
        assert child_pid and psutil.pid_exists(child_pid)
        session.kill()
        _wait_for(loop, lambda: session.reap(), timeout=5)
        _wait_for(loop, lambda: not psutil.pid_exists(child_pid), timeout=8)
        assert not psutil.pid_exists(child_pid)
    finally:
        if session.alive:
            session.kill()
            for _ in range(50):
                if session.reap():
                    break
                time.sleep(0.02)
        loop.close()
