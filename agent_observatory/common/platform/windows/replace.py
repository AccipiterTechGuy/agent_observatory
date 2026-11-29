"""Windows replace that goes through while readers hold the target — a POSIX-semantics rename.

The Windows half of :func:`common.platform.make_file_replacer`. ``os.replace`` is
``MoveFileExW(MOVEFILE_REPLACE_EXISTING)``, the legacy rename: it refuses (WinError 5) while ANY
handle is open on the target, even one that shared DELETE access. ``SetFileInformationByHandle``
with ``FileRenameInfoEx`` and ``FILE_RENAME_FLAG_POSIX_SEMANTICS`` (Windows 10 1709+, NTFS)
replaces a target whose open handles all shared DELETE — the readers of
:func:`observatory.platform.make_shared_reader` — and those readers keep the contents they
opened, as on POSIX. See the ``FILE_RENAME_INFORMATION`` reference ("replacing a file even if
there are existing handles to it") and bpo-36656.

A reader that did NOT share DELETE (a plain ``open()``, an indexer, a virus scan) still refuses
for a moment, so every attempt is retried briefly on PermissionError, and the final one is the
legacy ``os.replace`` — the POSIX path can never fail a write the legacy rename would have
landed. A volume or build without the flag (FAT/exFAT, some network shares, Windows before
1709) — or any other refusal of the POSIX call — falls back to ``os.replace`` for that attempt,
which gives the authoritative error.

``ctypes.WinDLL`` exists only on Windows, so it is reached at call time and this module still
imports on any host (the dispatch tests build this class on Linux).
"""

from __future__ import annotations

import ctypes
import functools
import os
import time

from ..base import FileReplacer

#: Waits between attempts while the target is held open by a reader that did not share DELETE
#: — ~2.9 s in all, then the last attempt's error is raised.
_BACKOFF_S = (0.01, 0.02, 0.05, 0.1, 0.2, 0.3, 0.5, 0.75, 1.0)

_DELETE = 0x00010000
_SYNCHRONIZE = 0x00100000
_FILE_SHARE_ALL = 0x00000001 | 0x00000002 | 0x00000004      # READ | WRITE | DELETE
_OPEN_EXISTING = 3
_FILE_ATTRIBUTE_NORMAL = 0x80
_FILE_RENAME_INFO_EX = 22                                    # FILE_INFO_BY_HANDLE_CLASS
_RENAME_FLAGS = 0x1 | 0x2               # FILE_RENAME_FLAG_REPLACE_IF_EXISTS | _POSIX_SEMANTICS


class _RenameInfo(ctypes.Structure):
    """``FILE_RENAME_INFO`` with the ``Flags`` arm of its union; ``FileName`` runs past the end."""
    _fields_ = [("Flags", ctypes.c_uint32), ("RootDirectory", ctypes.c_void_p),
                ("FileNameLength", ctypes.c_uint32), ("FileName", ctypes.c_wchar * 1)]


def rename_info(dst: str):
    """The ``FILE_RENAME_INFO`` buffer naming ``dst`` (a full path): ``(buffer, size)``."""
    name = os.path.abspath(dst).encode("utf-16-le")
    size = max(ctypes.sizeof(_RenameInfo), _RenameInfo.FileName.offset + len(name) + 2)
    buf = ctypes.create_string_buffer(size)                  # zeroed: the name ends in NUL
    info = _RenameInfo.from_buffer(buf)
    info.Flags = _RENAME_FLAGS
    info.FileNameLength = len(name)
    ctypes.memmove(ctypes.addressof(info) + _RenameInfo.FileName.offset, name, len(name))
    return buf, size


@functools.lru_cache(maxsize=1)
def _kernel32():
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)     # a private instance: its argtypes
    k32.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32,
                                ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
                                ctypes.c_void_p]             # are nobody else's
    k32.CreateFileW.restype = ctypes.c_void_p
    k32.SetFileInformationByHandle.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p,
                                               ctypes.c_uint32]
    k32.SetFileInformationByHandle.restype = ctypes.c_int
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    k32.CloseHandle.restype = ctypes.c_int
    return k32


def posix_rename(src, dst) -> None:
    """Rename ``src`` over ``dst`` with POSIX semantics; raises OSError (``winerror`` set)."""
    k32 = _kernel32()
    handle = k32.CreateFileW(os.fspath(src), _DELETE | _SYNCHRONIZE, _FILE_SHARE_ALL, None,
                             _OPEN_EXISTING, _FILE_ATTRIBUTE_NORMAL, None)
    if handle is None or handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        buf, size = rename_info(os.fspath(dst))
        if not k32.SetFileInformationByHandle(handle, _FILE_RENAME_INFO_EX, buf, size):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        k32.CloseHandle(handle)


class WindowsFileReplacer(FileReplacer):
    name = "windows-posix-rename"

    def replace(self, src, dst) -> None:
        for delay in _BACKOFF_S:
            try:
                self._attempt(src, dst)
                return
            except PermissionError:
                time.sleep(delay)
        os.replace(src, dst)             # the last word, and its error, is the legacy rename's

    @staticmethod
    def _attempt(src, dst) -> None:
        try:
            posix_rename(src, dst)
        except PermissionError:
            raise
        except OSError:
            os.replace(src, dst)         # no POSIX rename here: the legacy one, its own error
