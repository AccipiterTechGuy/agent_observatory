"""Windows reads that let a writer replace the file mid-read — ``FILE_SHARE_DELETE``.

The Windows half of :func:`observatory.platform.make_shared_reader`. Python's ``open()`` on
Windows asks for READ|WRITE sharing but not DELETE, and replacing a file deletes the target:
while a reader holds it open that way the replace fails (WinError 5/32). A state file the UI polls
(the Lab registry, read by three threads in its own concurrency test) could then never be saved.
Opening with FILE_SHARE_DELETE lets the POSIX-semantics rename of ``common/platform/windows/replace.py`` go through
(the legacy ``os.replace`` refuses even then); this reader keeps the old contents it already
opened, exactly as on POSIX.

``ctypes.WinDLL`` and ``msvcrt`` are touched at call time, not at import: the dispatch tests
fake Windows on a Linux host and must still import (and build) this class there.
"""

from __future__ import annotations

import ctypes
import functools
import os

from ..base import SharedReader

_GENERIC_READ = 0x80000000
_FILE_SHARE_ALL = 0x00000001 | 0x00000002 | 0x00000004      # READ | WRITE | DELETE
_OPEN_EXISTING = 3
_FILE_ATTRIBUTE_NORMAL = 0x80
_ERROR_NOT_FOUND = (2, 3)                                    # FILE / PATH not found


@functools.lru_cache(maxsize=1)
def _kernel32():
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)     # a private instance: its argtypes
    k32.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
                                ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
                                ctypes.c_void_p]             # are nobody else's
    k32.CreateFileW.restype = ctypes.c_void_p
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = ctypes.c_int
    return k32


class WindowsSharedReader(SharedReader):
    name = "windows-share-delete"

    def read_text(self, path, encoding: str = "utf-8") -> str:
        import msvcrt

        k32 = _kernel32()
        handle = k32.CreateFileW(os.fspath(path), _GENERIC_READ, _FILE_SHARE_ALL, None,
                                 _OPEN_EXISTING, _FILE_ATTRIBUTE_NORMAL, None)
        if handle is None or handle == ctypes.c_void_p(-1).value:
            err = ctypes.get_last_error()
            if err in _ERROR_NOT_FOUND:
                raise FileNotFoundError(2, "No such file or directory", os.fspath(path))
            raise ctypes.WinError(err)
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY)
        except BaseException:
            k32.CloseHandle(handle)
            raise
        with open(fd, "r", encoding=encoding) as fh:          # owns (and closes) the handle
            return fh.read()
