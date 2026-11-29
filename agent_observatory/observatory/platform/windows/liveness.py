"""Windows stdlib process liveness — ``OpenProcess`` + ``GetExitCodeProcess``.

The Windows half of :func:`observatory.platform.make_pid_probe`. NEVER ``os.kill(pid, 0)`` here:
on Windows that is ``TerminateProcess`` with exit code 0, not a probe. A process is alive when
it can be opened for limited query and its exit code is still ``STILL_ACTIVE``; one that cannot
be opened at all (gone, or not ours to query) is "no" — the same answer ``kill -0`` gives for
another user's process on POSIX. ``ctypes.WinDLL`` exists only on Windows, so it is reached at
call time and this module still imports on any host.
"""

from __future__ import annotations

import ctypes

from ..base import PidProbe

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259


class WindowsPidProbe(PidProbe):
    name = "windows-openprocess"
    supported = True

    def alive(self, pid: int) -> bool:
        if pid <= 0:
            return False
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == _STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
