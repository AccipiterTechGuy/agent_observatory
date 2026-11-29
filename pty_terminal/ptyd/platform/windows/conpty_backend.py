"""Native Windows ConPTY backend.

This module is imported only by ``ptyd.platform`` on Windows.  It deliberately uses
the Windows API through ``ctypes`` instead of importing pywin32 or pywinpty: the
core tier has one conditional-free dependency set, and the backend remains available
on a clean Python installation.  ConPTY's pipe handles are not selector-compatible,
so :class:`ConPTYBackend` supplies the reader-thread bridge required by
``PtySession``'s OS-neutral contract.
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import threading
from ctypes import wintypes
from dataclasses import dataclass
from typing import Any, Callable

from ..base import NOT_EXITED, PtyBackend


_SIZE_T = ctypes.c_size_t
_ULONG_PTR = ctypes.c_void_p
_HRESULT = ctypes.c_long


# Process/console constants from the Windows SDK.  Keeping these local avoids a
# win32 package dependency in the production core tier.
_ERROR_BROKEN_PIPE = 109
_ERROR_HANDLE_EOF = 38
_ERROR_PIPE_CONNECTED = 535
_ERROR_OPERATION_ABORTED = 995
_ERROR_INSUFFICIENT_BUFFER = 122
_WAIT_OBJECT_0 = 0
_WAIT_TIMEOUT = 258
_WAIT_FAILED = 0xFFFFFFFF
_STILL_ACTIVE = 259
_HANDLE_FLAG_INHERIT = 1
_STARTF_USESTDHANDLES = 0x00000100
_FILE_FLAG_FIRST_PIPE_INSTANCE = 0x00080000
_FILE_ATTRIBUTE_NORMAL = 0x00000080
_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_OPEN_EXISTING = 3
_PIPE_ACCESS_INBOUND = 0x00000001
_PIPE_ACCESS_OUTBOUND = 0x00000002
_PIPE_TYPE_BYTE = 0x00000000
_PIPE_READMODE_BYTE = 0x00000000
_PIPE_WAIT = 0x00000000
_CREATE_NEW_PROCESS_GROUP = 0x00000200
_CREATE_SUSPENDED = 0x00000004
_CREATE_UNICODE_ENVIRONMENT = 0x00000400
_EXTENDED_STARTUPINFO_PRESENT = 0x00080000
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE = 0x00020016


class _COORD(ctypes.Structure):
    _fields_ = [("X", wintypes.SHORT), ("Y", wintypes.SHORT)]


class _STARTUPINFO(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD),
        ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD),
        ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD),
        ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.POINTER(wintypes.BYTE)),
        ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class _STARTUPINFOEX(ctypes.Structure):
    _fields_ = [
        ("StartupInfo", _STARTUPINFO),
        ("lpAttributeList", wintypes.LPVOID),
    ]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE),
        ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD),
        ("dwThreadId", wintypes.DWORD),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", _SIZE_T),
        ("MaximumWorkingSetSize", _SIZE_T),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", _ULONG_PTR),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", _SIZE_T),
        ("JobMemoryLimit", _SIZE_T),
        ("PeakProcessMemoryUsed", _SIZE_T),
        ("PeakJobMemoryUsed", _SIZE_T),
    ]


def _winerror(operation: str) -> OSError:
    error = ctypes.get_last_error()
    return OSError(error, f"{operation} failed with WinError {error}")


def _valid_handle(handle: Any) -> bool:
    if handle is None:
        return False
    try:
        value = handle.value if hasattr(handle, "value") else handle
        return bool(value) and value not in {-1, ctypes.c_void_p(-1).value}
    except Exception:
        return False


@dataclass
class _ConPTYEndpoint:
    input_handle: Any
    output_handle: Any
    pseudo_console: Any
    process_handle: Any
    thread_handle: Any
    job_handle: Any
    pid: int
    stop_reader: threading.Event
    reader_thread: threading.Thread | None = None
    reader_error: str | None = None
    closed: bool = False
    eof_sent: bool = False


class _WinApi:
    """Late-bound kernel32 declarations so importing the module stays portable."""

    def __init__(self) -> None:
        try:
            self.k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        except AttributeError as exc:  # makes fake-platform import tests explicit
            raise RuntimeError("ConPTY is available only on native Windows") from exc

        k = self.k32
        self.CreatePipe = k.CreatePipe
        self.CreatePipe.argtypes = [ctypes.POINTER(wintypes.HANDLE),
                                    ctypes.POINTER(wintypes.HANDLE), wintypes.LPVOID,
                                    wintypes.DWORD]
        self.CreatePipe.restype = wintypes.BOOL
        self.CreateNamedPipeW = k.CreateNamedPipeW
        self.CreateNamedPipeW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
            wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        ]
        self.CreateNamedPipeW.restype = wintypes.HANDLE
        self.CreateFileW = k.CreateFileW
        self.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        self.CreateFileW.restype = wintypes.HANDLE
        self.ConnectNamedPipe = k.ConnectNamedPipe
        self.ConnectNamedPipe.argtypes = [wintypes.HANDLE, wintypes.LPVOID]
        self.ConnectNamedPipe.restype = wintypes.BOOL
        self.SetHandleInformation = k.SetHandleInformation
        self.SetHandleInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD]
        self.SetHandleInformation.restype = wintypes.BOOL
        self.CloseHandle = k.CloseHandle
        self.CloseHandle.argtypes = [wintypes.HANDLE]
        self.CloseHandle.restype = wintypes.BOOL
        self.CreatePseudoConsole = getattr(k, "CreatePseudoConsole", None)
        if self.CreatePseudoConsole is not None:
            self.CreatePseudoConsole.argtypes = [
                _COORD, wintypes.HANDLE, wintypes.HANDLE, wintypes.DWORD,
                ctypes.POINTER(wintypes.HANDLE),
            ]
            self.CreatePseudoConsole.restype = _HRESULT
        self.ResizePseudoConsole = getattr(k, "ResizePseudoConsole", None)
        if self.ResizePseudoConsole is not None:
            self.ResizePseudoConsole.argtypes = [wintypes.HANDLE, _COORD]
            self.ResizePseudoConsole.restype = _HRESULT
        self.ClosePseudoConsole = getattr(k, "ClosePseudoConsole", None)
        if self.ClosePseudoConsole is not None:
            self.ClosePseudoConsole.argtypes = [wintypes.HANDLE]
            self.ClosePseudoConsole.restype = None
        self.InitializeProcThreadAttributeList = k.InitializeProcThreadAttributeList
        self.InitializeProcThreadAttributeList.argtypes = [
            wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(_SIZE_T)
        ]
        self.InitializeProcThreadAttributeList.restype = wintypes.BOOL
        self.UpdateProcThreadAttribute = k.UpdateProcThreadAttribute
        self.UpdateProcThreadAttribute.argtypes = [
            wintypes.LPVOID, wintypes.DWORD, _SIZE_T, wintypes.LPVOID,
            _SIZE_T, wintypes.LPVOID, ctypes.POINTER(_SIZE_T)
        ]
        self.UpdateProcThreadAttribute.restype = wintypes.BOOL
        self.DeleteProcThreadAttributeList = k.DeleteProcThreadAttributeList
        self.DeleteProcThreadAttributeList.argtypes = [wintypes.LPVOID]
        self.DeleteProcThreadAttributeList.restype = None
        self.CreateProcessW = k.CreateProcessW
        self.CreateProcessW.argtypes = [
            wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.LPVOID, wintypes.LPVOID,
            wintypes.BOOL, wintypes.DWORD, wintypes.LPVOID, wintypes.LPCWSTR,
            ctypes.POINTER(_STARTUPINFOEX), ctypes.POINTER(_PROCESS_INFORMATION),
        ]
        self.CreateProcessW.restype = wintypes.BOOL
        self.ResumeThread = k.ResumeThread
        self.ResumeThread.argtypes = [wintypes.HANDLE]
        self.ResumeThread.restype = wintypes.DWORD
        self.ReadFile = k.ReadFile
        self.ReadFile.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                                  ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
        self.ReadFile.restype = wintypes.BOOL
        self.WriteFile = k.WriteFile
        self.WriteFile.argtypes = [wintypes.HANDLE, wintypes.LPCVOID, wintypes.DWORD,
                                   ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
        self.WriteFile.restype = wintypes.BOOL
        self.CancelIoEx = getattr(k, "CancelIoEx", None)
        if self.CancelIoEx is not None:
            self.CancelIoEx.argtypes = [wintypes.HANDLE, wintypes.LPVOID]
            self.CancelIoEx.restype = wintypes.BOOL
        self.WaitForSingleObject = k.WaitForSingleObject
        self.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        self.WaitForSingleObject.restype = wintypes.DWORD
        self.GetExitCodeProcess = k.GetExitCodeProcess
        self.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        self.GetExitCodeProcess.restype = wintypes.BOOL
        self.TerminateJobObject = k.TerminateJobObject
        self.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        self.TerminateJobObject.restype = wintypes.BOOL
        self.TerminateProcess = k.TerminateProcess
        self.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        self.TerminateProcess.restype = wintypes.BOOL
        self.CreateJobObjectW = k.CreateJobObjectW
        self.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
        self.CreateJobObjectW.restype = wintypes.HANDLE
        self.SetInformationJobObject = k.SetInformationJobObject
        self.SetInformationJobObject.argtypes = [
            wintypes.HANDLE, wintypes.INT, wintypes.LPVOID, wintypes.DWORD
        ]
        self.SetInformationJobObject.restype = wintypes.BOOL
        self.AssignProcessToJobObject = k.AssignProcessToJobObject
        self.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        self.AssignProcessToJobObject.restype = wintypes.BOOL


class ConPTYBackend(PtyBackend):
    """ConPTY process and byte-stream implementation for native Windows."""

    name = "windows-conpty"
    # ProactorEventLoop cannot register a pipe handle with add_reader/add_writer.
    asyncio_fd = False
    blocking_write = True

    def __init__(self) -> None:
        self._api: _WinApi | None = None
        self._endpoints: dict[int, _ConPTYEndpoint] = {}

    @property
    def api(self) -> _WinApi:
        if self._api is None:
            self._api = _WinApi()
        return self._api

    def _close_handle(self, handle: Any) -> None:
        if _valid_handle(handle):
            self.api.CloseHandle(handle)

    def spawn(self, argv: list[str], cwd: str, env: dict[str, str]) -> tuple[int, Any]:
        if not argv:
            raise ValueError("argv is empty")
        api = self.api
        if api.CreatePseudoConsole is None or api.ResizePseudoConsole is None:
            raise NotImplementedError("this Windows kernel does not provide ConPTY")

        parent_input = wintypes.HANDLE()
        conpty_input = wintypes.HANDLE()
        parent_output = wintypes.HANDLE()
        conpty_output = wintypes.HANDLE()
        pseudo_console = wintypes.HANDLE()
        job = wintypes.HANDLE()
        process = _PROCESS_INFORMATION()
        attr_list = wintypes.LPVOID()
        attr_buffer = None
        try:
            # ConPTY's input/output endpoints are connected named-pipe server
            # handles.  The parent keeps the opposite client ends: input is
            # parent-write/server-read, output is server-write/parent-read.
            pipe_prefix = rf"\\.\pipe\ptyd-{os.getpid()}-{id(self):x}-{len(self._endpoints):x}"
            input_name = pipe_prefix + "-in"
            output_name = pipe_prefix + "-out"
            pipe_mode = _PIPE_TYPE_BYTE | _PIPE_READMODE_BYTE | _PIPE_WAIT
            conpty_input = api.CreateNamedPipeW(
                input_name,
                _PIPE_ACCESS_INBOUND | _PIPE_ACCESS_OUTBOUND | _FILE_FLAG_FIRST_PIPE_INSTANCE,
                pipe_mode, 1, 131072, 131072, 0, None,
            )
            if not _valid_handle(conpty_input):
                raise _winerror("CreateNamedPipeW(input)")
            conpty_output = api.CreateNamedPipeW(
                output_name,
                _PIPE_ACCESS_INBOUND | _PIPE_ACCESS_OUTBOUND | _FILE_FLAG_FIRST_PIPE_INSTANCE,
                pipe_mode, 1, 131072, 131072, 0, None,
            )
            if not _valid_handle(conpty_output):
                raise _winerror("CreateNamedPipeW(output)")
            parent_input = api.CreateFileW(
                input_name, _GENERIC_WRITE, 0, None, _OPEN_EXISTING,
                _FILE_ATTRIBUTE_NORMAL, None,
            )
            if not _valid_handle(parent_input):
                raise _winerror("CreateFileW(input)")
            parent_output = api.CreateFileW(
                output_name, _GENERIC_READ, 0, None, _OPEN_EXISTING,
                _FILE_ATTRIBUTE_NORMAL, None,
            )
            if not _valid_handle(parent_output):
                raise _winerror("CreateFileW(output)")
            for handle, label in ((conpty_input, "input"), (conpty_output, "output")):
                if api.ConnectNamedPipe(handle, None):
                    continue
                error = ctypes.get_last_error()
                if error != _ERROR_PIPE_CONNECTED:
                    raise _winerror(f"ConnectNamedPipe({label})")

            hr = api.CreatePseudoConsole(
                _COORD(80, 24), conpty_input, conpty_output, 0, ctypes.byref(pseudo_console)
            )
            if hr != 0:
                raise OSError(f"CreatePseudoConsole failed with HRESULT 0x{hr & 0xffffffff:08x}")

            size = _SIZE_T(0)
            api.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(size))
            if not size.value:
                error = ctypes.get_last_error()
                if error != _ERROR_INSUFFICIENT_BUFFER:
                    raise _winerror("InitializeProcThreadAttributeList(size)")
            attr_buffer = (ctypes.c_byte * int(size.value))()
            attr_list = ctypes.cast(attr_buffer, wintypes.LPVOID)
            if not api.InitializeProcThreadAttributeList(attr_list, 1, 0, ctypes.byref(size)):
                raise _winerror("InitializeProcThreadAttributeList")
            if not api.UpdateProcThreadAttribute(
                    attr_list, 0, _PROC_THREAD_ATTRIBUTE_PSEUDOCONSOLE,
                    ctypes.byref(pseudo_console), ctypes.sizeof(pseudo_console), None, None):
                raise _winerror("UpdateProcThreadAttribute(PSEUDOCONSOLE)")

            startup = _STARTUPINFOEX()
            startup.StartupInfo.cb = ctypes.sizeof(startup)
            # ConPTY supplies the child's console streams through the pseudo
            # console attribute.  Mark the standard handles explicitly absent
            # so CreateProcess does not retain unrelated runner handles.
            startup.StartupInfo.dwFlags = _STARTF_USESTDHANDLES
            startup.lpAttributeList = attr_list
            command_line = ctypes.create_unicode_buffer(subprocess.list2cmdline(argv))
            environment = self._environment_block(env)
            flags = (_EXTENDED_STARTUPINFO_PRESENT | _CREATE_SUSPENDED |
                     _CREATE_NEW_PROCESS_GROUP | _CREATE_UNICODE_ENVIRONMENT)
            if not api.CreateProcessW(
                    None, command_line, None, None, False, flags, environment,
                    cwd or None, ctypes.byref(startup), ctypes.byref(process)):
                raise _winerror("CreateProcessW(ConPTY)")
            job = api.CreateJobObjectW(None, None)
            if not _valid_handle(job):
                raise _winerror("CreateJobObjectW")
            limits = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            limits.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not api.SetInformationJobObject(
                    job, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, ctypes.byref(limits),
                    ctypes.sizeof(limits)):
                raise _winerror("SetInformationJobObject")
            if not api.AssignProcessToJobObject(job, process.hProcess):
                raise _winerror("AssignProcessToJobObject")
            if api.ResumeThread(process.hThread) == 0xFFFFFFFF:
                raise _winerror("ResumeThread")
            # Keep both connected server ends alive through resume so the
            # suspended child has a live pseudoconsole during attachment.  The
            # parent retains the opposite client ends in the session endpoint.
            self._close_handle(conpty_input)
            conpty_input = wintypes.HANDLE()
            self._close_handle(conpty_output)
            conpty_output = wintypes.HANDLE()

            pid = int(process.dwProcessId)
            endpoint = _ConPTYEndpoint(
                input_handle=parent_input, output_handle=parent_output,
                pseudo_console=pseudo_console, process_handle=process.hProcess,
                thread_handle=process.hThread, job_handle=job, pid=pid,
                stop_reader=threading.Event(),
            )
            self._endpoints[pid] = endpoint
            # Ownership moved into endpoint.
            parent_input = parent_output = pseudo_console = job = wintypes.HANDLE()
            process.hProcess = process.hThread = wintypes.HANDLE()
            return pid, endpoint
        finally:
            if attr_list:
                try:
                    api.DeleteProcThreadAttributeList(attr_list)
                except Exception:
                    pass
            self._close_handle(conpty_input)
            self._close_handle(conpty_output)
            self._close_handle(parent_input)
            self._close_handle(parent_output)
            if _valid_handle(process.hProcess):
                api.TerminateProcess(process.hProcess, 1)
                self._close_handle(process.hProcess)
            self._close_handle(process.hThread)
            if _valid_handle(pseudo_console):
                if api.ClosePseudoConsole is not None:
                    api.ClosePseudoConsole(pseudo_console)
                else:
                    self._close_handle(pseudo_console)
            self._close_handle(job)

    @staticmethod
    def _environment_block(env: dict[str, str]):
        values = [
            f"{key}={value}"
            for key, value in sorted(env.items(), key=lambda item: item[0].upper())
        ]
        # A Unicode environment block is a sequence of NUL-terminated strings plus
        # one final NUL (the buffer therefore ends in two NUL code units).
        return ctypes.create_unicode_buffer("\0".join(values) + "\0\0")

    def set_nonblocking(self, fd: Any) -> None:
        # ReadFile is intentionally blocking and runs in the backend reader thread.
        return None

    def set_winsize(self, fd: _ConPTYEndpoint, rows: int, cols: int) -> None:
        if fd.closed:
            return
        hr = self.api.ResizePseudoConsole(
            fd.pseudo_console, _COORD(max(1, int(cols)), max(1, int(rows)))
        )
        if hr != 0:
            raise OSError(f"ResizePseudoConsole failed with HRESULT 0x{hr & 0xffffffff:08x}")

    def read(self, fd: _ConPTYEndpoint, size: int) -> bytes:
        if fd.closed:
            return b""
        buf = ctypes.create_string_buffer(max(1, int(size)))
        count = wintypes.DWORD()
        if not self.api.ReadFile(fd.output_handle, buf, len(buf), ctypes.byref(count), None):
            error = ctypes.get_last_error()
            if error in (_ERROR_BROKEN_PIPE, _ERROR_HANDLE_EOF, _ERROR_OPERATION_ABORTED):
                return b""
            raise OSError(error, f"ReadFile(ConPTY) failed with WinError {error}")
        return bytes(buf.raw[:count.value])

    def write(self, fd: _ConPTYEndpoint, data) -> int:
        if fd.closed:
            raise OSError(6, "ConPTY input handle is closed")
        payload = bytes(data)
        if not payload:
            return 0
        buf = ctypes.create_string_buffer(payload)
        count = wintypes.DWORD()
        if not self.api.WriteFile(fd.input_handle, buf, len(payload), ctypes.byref(count), None):
            raise _winerror("WriteFile(ConPTY)")
        return int(count.value)

    def cancel_write(self, fd: _ConPTYEndpoint) -> None:
        """Cancel a synchronous WriteFile so its worker thread can be joined."""
        if self.api.CancelIoEx is not None and _valid_handle(fd.input_handle):
            self.api.CancelIoEx(fd.input_handle, None)

    def wait_writable(self, fd: Any, timeout: float) -> None:
        # WriteFile performs the blocking backpressure wait itself.
        return None

    def start_reader(self, endpoint: _ConPTYEndpoint, on_data: Callable[[bytes], None],
                     on_eof: Callable[[], None]) -> None:
        if endpoint.reader_thread is not None:
            return
        endpoint.stop_reader.clear()

        def run() -> None:
            try:
                while not endpoint.stop_reader.is_set():
                    chunk = self.read(endpoint, 65536)
                    if not chunk:
                        break
                    on_data(chunk)
            except (OSError, ValueError) as exc:
                # A closed/cancelled ConPTY pipe is its EOF signal. The session
                # still performs the authoritative process wait on the event loop.
                endpoint.reader_error = repr(exc)
            finally:
                if not endpoint.eof_sent:
                    endpoint.eof_sent = True
                    on_eof()

        endpoint.reader_thread = threading.Thread(
            target=run, name=f"ptyd-conpty-{endpoint.pid}", daemon=True
        )
        endpoint.reader_thread.start()

    def stop_reader(self, endpoint: _ConPTYEndpoint) -> None:
        endpoint.stop_reader.set()
        if self.api.CancelIoEx is not None and _valid_handle(endpoint.output_handle):
            self.api.CancelIoEx(endpoint.output_handle, None)
        thread = endpoint.reader_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        endpoint.reader_thread = None

    def kill(self, pid: int, sig: int) -> None:
        endpoint = self._endpoints.get(int(pid))
        if endpoint is None or endpoint.closed:
            return
        # The job's kill-on-close limit is the descendant cleanup guarantee. An
        # explicit TerminateJobObject also makes SIGTERM/SIGKILL equally prompt;
        # ptyd's manager still retains its two-stage wait/reap protocol.
        code = max(1, min(0xFFFFFFFF, abs(int(sig or 1))))
        if not self.api.TerminateJobObject(endpoint.job_handle, code):
            if not self.api.TerminateProcess(endpoint.process_handle, code):
                raise _winerror("TerminateJobObject")

    def waitpid(self, pid: int) -> int | None:
        endpoint = self._endpoints.get(int(pid))
        if endpoint is None or endpoint.closed:
            return -1
        result = self.api.WaitForSingleObject(endpoint.process_handle, 0)
        if result == _WAIT_TIMEOUT:
            return NOT_EXITED
        if result == _WAIT_FAILED:
            raise _winerror("WaitForSingleObject")
        code = wintypes.DWORD()
        if not self.api.GetExitCodeProcess(endpoint.process_handle, ctypes.byref(code)):
            raise _winerror("GetExitCodeProcess")
        if code.value == _STILL_ACTIVE and result != _WAIT_OBJECT_0:
            return NOT_EXITED
        return int(code.value)

    def close(self, fd: _ConPTYEndpoint) -> None:
        if fd.closed:
            return
        fd.closed = True
        self.stop_reader(fd)
        self._close_handle(fd.input_handle)
        self._close_handle(fd.output_handle)
        if _valid_handle(fd.pseudo_console):
            if self.api.ClosePseudoConsole is not None:
                self.api.ClosePseudoConsole(fd.pseudo_console)
            else:
                self._close_handle(fd.pseudo_console)
        self._close_handle(fd.thread_handle)
        self._close_handle(fd.process_handle)
        self._close_handle(fd.job_handle)
        self._endpoints.pop(fd.pid, None)
