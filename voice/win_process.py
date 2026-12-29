"""Windows instance coordination, create-time process ownership."""

import ctypes as C
from ctypes import wintypes as W
import hashlib
import math
import msvcrt
import os
from pathlib import Path
import subprocess
import threading
import time

from .environment import managed_root

MUTEX_NAME = r"Local\VoiceFrameworkDesktopMutex_v1"
RAISE_EVENT_NAME = r"Local\VoiceFrameworkPanelRaise_v1"
ERROR_ALREADY_EXISTS = 183
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 258
INFINITE = 0xFFFFFFFF
DUPLICATE_SAME_ACCESS = 0x2
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
JOB_OBJECT_BASIC_PROCESS_ID_LIST = 3
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x20002
PROC_THREAD_ATTRIBUTE_JOB_LIST = 0x2000D
EXTENDED_STARTUPINFO_PRESENT = 0x80000
CREATE_NO_WINDOW = 0x08000000
ABOVE_NORMAL_PRIORITY_CLASS = 0x00008000
STARTF_USESTDHANDLES = 0x100
CREATE_SUSPENDED = 0x4
# PROCESS_TERMINATE | PROCESS_SET_QUOTA | PROCESS_SUSPEND_RESUME
_ADOPT_ACCESS = 0x0001 | 0x0100 | 0x0800


class BasicJobLimits(C.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", C.c_int64), ("PerJobUserTimeLimit", C.c_int64),
        ("LimitFlags", W.DWORD), ("MinimumWorkingSetSize", C.c_size_t),
        ("MaximumWorkingSetSize", C.c_size_t), ("ActiveProcessLimit", W.DWORD),
        ("Affinity", C.c_size_t), ("PriorityClass", W.DWORD), ("SchedulingClass", W.DWORD),
    ]


class JobLimits(C.Structure):
    _fields_ = [
        ("BasicLimitInformation", BasicJobLimits), ("IoInfo", C.c_uint64 * 6),
        ("ProcessMemoryLimit", C.c_size_t), ("JobMemoryLimit", C.c_size_t),
        ("PeakProcessMemoryUsed", C.c_size_t), ("PeakJobMemoryUsed", C.c_size_t),
    ]


class StartupInfo(C.Structure):
    _fields_ = [
        ("cb", W.DWORD), ("lpReserved", W.LPWSTR), ("lpDesktop", W.LPWSTR), ("lpTitle", W.LPWSTR),
        ("dwX", W.DWORD), ("dwY", W.DWORD), ("dwXSize", W.DWORD), ("dwYSize", W.DWORD),
        ("dwXCountChars", W.DWORD), ("dwYCountChars", W.DWORD), ("dwFillAttribute", W.DWORD),
        ("dwFlags", W.DWORD), ("wShowWindow", W.WORD), ("cbReserved2", W.WORD),
        ("lpReserved2", C.c_void_p), ("hStdInput", W.HANDLE), ("hStdOutput", W.HANDLE),
        ("hStdError", W.HANDLE),
    ]


class StartupInfoEx(C.Structure):
    _fields_ = [("StartupInfo", StartupInfo), ("lpAttributeList", C.c_void_p)]


class ProcessInfo(C.Structure):
    _fields_ = [("hProcess", W.HANDLE), ("hThread", W.HANDLE), ("dwProcessId", W.DWORD), ("dwThreadId", W.DWORD)]


_kernel = C.WinDLL("kernel32", use_last_error=True)


def _bind(name, result, *args):
    api = getattr(_kernel, name)
    api.restype = result
    api.argtypes = args
    return api


_close_handle = _bind("CloseHandle", W.BOOL, W.HANDLE)
_create_event = _bind("CreateEventW", W.HANDLE, C.c_void_p, W.BOOL, W.BOOL, W.LPCWSTR)
_set_event = _bind("SetEvent", W.BOOL, W.HANDLE)
_create_mutex = _bind("CreateMutexW", W.HANDLE, C.c_void_p, W.BOOL, W.LPCWSTR)
_wait = _bind("WaitForSingleObject", W.DWORD, W.HANDLE, W.DWORD)
_current_process = _bind("GetCurrentProcess", W.HANDLE)
_duplicate_handle = _bind("DuplicateHandle", W.BOOL, W.HANDLE, W.HANDLE, W.HANDLE,
                          C.POINTER(W.HANDLE), W.DWORD, W.BOOL, W.DWORD)
_create_job = _bind("CreateJobObjectW", W.HANDLE, C.c_void_p, W.LPCWSTR)
_set_job_info = _bind("SetInformationJobObject", W.BOOL, W.HANDLE, C.c_int, C.c_void_p, W.DWORD)
_query_job_info = _bind("QueryInformationJobObject", W.BOOL, W.HANDLE, C.c_int, C.c_void_p, W.DWORD, C.c_void_p)
_terminate_job = _bind("TerminateJobObject", W.BOOL, W.HANDLE, W.UINT)
_in_job = _bind("IsProcessInJob", W.BOOL, W.HANDLE, W.HANDLE, C.POINTER(W.BOOL))
_init_attrs = _bind("InitializeProcThreadAttributeList", W.BOOL, C.c_void_p, W.DWORD, W.DWORD,
                    C.POINTER(C.c_size_t))
_update_attrs = _bind("UpdateProcThreadAttribute", W.BOOL, C.c_void_p, W.DWORD, C.c_size_t, C.c_void_p,
                      C.c_size_t, C.c_void_p, C.c_void_p)
_delete_attrs = _bind("DeleteProcThreadAttributeList", None, C.c_void_p)
_create_process = _bind("CreateProcessW", W.BOOL, W.LPCWSTR, W.LPWSTR, C.c_void_p, C.c_void_p, W.BOOL,
                        W.DWORD, C.c_void_p, W.LPCWSTR, C.POINTER(StartupInfoEx), C.POINTER(ProcessInfo))
_exit_code = _bind("GetExitCodeProcess", W.BOOL, W.HANDLE, C.POINTER(W.DWORD))
_terminate_process = _bind("TerminateProcess", W.BOOL, W.HANDLE, W.UINT)
_open_process = _bind("OpenProcess", W.HANDLE, W.DWORD, W.BOOL, W.DWORD)
_assign_to_job = _bind("AssignProcessToJobObject", W.BOOL, W.HANDLE, W.HANDLE)
# subprocess closes the primary thread handle, so resume the process as a whole.
_resume_process = C.WinDLL("ntdll").NtResumeProcess
_resume_process.restype, _resume_process.argtypes = W.LONG, (W.HANDLE,)


def _check(result):
    if not result:
        raise C.WinError(C.get_last_error())
    return result


def _duplicate(handle, *, inheritable=False):
    current = _current_process()
    duplicate = W.HANDLE()
    _check(_duplicate_handle(current, handle, current, C.byref(duplicate), 0, inheritable,
                             DUPLICATE_SAME_ACCESS))
    return duplicate.value


def _wait_signaled(handle, milliseconds):
    result = _wait(handle, milliseconds)
    if result == WAIT_OBJECT_0:
        return True
    if result == WAIT_TIMEOUT:
        return False
    raise C.WinError(C.get_last_error())


class SingleInstance:
    @classmethod
    def for_profile(cls, name):
        # Keep one global hotkey owner. Only an identical profile can raise
        # that owner's window. The unnamed profile remains compatible with v1.
        if root := managed_root():
            # Keep the event name short and distinct even for two installs
            # with the same profile. A legacy suffix never starts with a dot.
            key = os.path.normcase(root) + "\0" + name.casefold()
            suffix = "." + hashlib.sha256(os.fsencode(key)).hexdigest()
        else:
            suffix = "_" + name.casefold() if name else ""
        return cls(MUTEX_NAME, RAISE_EVENT_NAME + suffix)

    def __init__(self, mutex_name=MUTEX_NAME, event_name=RAISE_EVENT_NAME):
        C.set_last_error(0)
        self._event = _check(_create_event(None, False, False, event_name))
        self.raise_event_present = C.get_last_error() == ERROR_ALREADY_EXISTS
        self._mutex = None
        try:
            C.set_last_error(0)
            self._mutex = _create_mutex(None, False, mutex_name)
            error = C.get_last_error()
            if not self._mutex:
                raise C.WinError(error)
            self.primary = error != ERROR_ALREADY_EXISTS
            if not self.primary:
                _close_handle(self._mutex)
                self._mutex = None
        except BaseException:
            self.close()
            raise

    def request_raise(self):
        return bool(self._event and _set_event(self._event))

    @property
    def raise_handle(self):
        """Borrow the auto-reset event until the instance is closed."""
        return self._event

    def take_raise_request(self):
        return bool(self._event and _wait_signaled(self._event, 0))

    def close(self):
        for name in ("_mutex", "_event"):
            handle = getattr(self, name)
            if handle:
                _close_handle(handle)
                setattr(self, name, None)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class ManagedProcess:
    def __init__(self, handle, pid, log_offset):
        self._handle = handle
        self.pid = pid
        self.log_offset = log_offset
        self.returncode = None
        self._lock = threading.Lock()

    @staticmethod
    def _read_exit_code(handle):
        code = W.DWORD()
        _check(_exit_code(handle, C.byref(code)))
        return code.value

    def poll(self):
        with self._lock:
            if self.returncode is None and self._handle and _wait_signaled(self._handle, 0):
                self.returncode = self._read_exit_code(self._handle)
            return self.returncode

    def wait(self, timeout=None):
        with self._lock:
            if self.returncode is not None:
                return self.returncode
            if self._handle is None:
                raise ValueError("Process handle is closed")
            handle = _duplicate(self._handle)
        try:
            milliseconds = INFINITE if timeout is None else min(INFINITE - 1, max(0, math.ceil(timeout * 1000)))
            if not _wait_signaled(handle, milliseconds):
                raise subprocess.TimeoutExpired(str(self.pid), timeout)
            code = self._read_exit_code(handle)
            with self._lock:
                self.returncode = code
            return code
        finally:
            _close_handle(handle)

    def terminate(self):
        with self._lock:
            handle = self._handle
            if handle and not _wait_signaled(handle, 0) and not _terminate_process(handle, 1):
                error = C.get_last_error()
                if not _wait_signaled(handle, 0):
                    raise C.WinError(error)

    kill = terminate

    def close(self):
        with self._lock:
            if self._handle:
                _close_handle(self._handle)
                self._handle = None


class WindowsJob:
    """Every child belongs to this job before its first instruction executes."""

    def __init__(self):
        self._lock = threading.Lock()
        self._exiting = []
        self._handle = _check(_create_job(None, None))
        try:
            limits = JobLimits()
            limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            _check(_set_job_info(self._handle, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                                 C.byref(limits), C.sizeof(limits)))
        except BaseException:
            self.close()
            raise

    def spawn(self, argv, *, cwd: str | Path, log=None, priority_class: int = 0):
        command = [os.fspath(arg) for arg in argv]
        with self._lock, open(os.devnull, "rb") as null_in, open(os.devnull, "wb") as null_out:
            if not self._handle:
                raise RuntimeError("Process job is closed")
            output = log if log is not None else null_out
            log_offset = log.tell() if log is not None else 0
            handles = []
            try:
                for stream in (null_in, output):
                    handles.append(_duplicate(msvcrt.get_osfhandle(stream.fileno()), inheritable=True))
                return self._create(command, os.fspath(cwd), handles, log_offset, priority_class=priority_class)
            finally:
                for handle in handles:
                    _close_handle(handle)

    def adopt_suspended(self, pid: int) -> None:
        """Own a process started with CREATE_SUSPENDED, then let it run.

        The caller must still hold the process handle so that the PID cannot be reused.
        """
        with self._lock:
            if not self._handle:
                raise RuntimeError("Process job is closed")
            handle = _check(_open_process(_ADOPT_ACCESS, False, pid))
            try:
                _check(_assign_to_job(self._handle, handle))
                if (status := _resume_process(handle)) < 0:
                    raise OSError(f"NtResumeProcess failed: 0x{status & 0xFFFFFFFF:08X}")
            finally:
                _close_handle(handle)

    def terminate_and_wait(self, timeout: float):
        """Stop only this job and confirm that even launcher descendants exited."""
        with self._lock:
            if not self._handle:
                return
            deadline = time.monotonic() + timeout
            if not self._exiting:
                # Job accounting drops terminating processes before their
                # sockets close. Pin the actual processes before termination.
                for pid in self._pids():
                    handle = _open_process(0x00101000, False, pid)  # SYNCHRONIZE | QUERY_LIMITED_INFORMATION
                    if not handle:
                        if C.get_last_error() == 87:  # already exited
                            continue
                        raise C.WinError(C.get_last_error())
                    try:
                        member = W.BOOL()
                        _check(_in_job(handle, self._handle, C.byref(member)))
                        if member.value:
                            self._exiting.append(handle)
                            handle = None
                    finally:
                        if handle:
                            _close_handle(handle)
            _check(_terminate_job(self._handle, 1))
            while self._exiting:
                milliseconds = max(0, math.ceil((deadline - time.monotonic()) * 1000))
                if not _wait_signaled(self._exiting[-1], milliseconds):
                    raise TimeoutError("子进程尚未完全退出，请重试卸载。")
                _close_handle(self._exiting.pop())

    def _pids(self):
        # JOBOBJECT_BASIC_PROCESS_ID_LIST has two DWORD counts followed by ULONG_PTRs.
        capacity = 16
        while True:
            buffer = C.create_string_buffer(8 + capacity * C.sizeof(C.c_size_t))
            if _query_job_info(self._handle, JOB_OBJECT_BASIC_PROCESS_ID_LIST,
                               buffer, C.sizeof(buffer), None):
                count = W.DWORD.from_buffer(buffer, 4).value
                return (C.c_size_t * count).from_buffer(buffer, 8)
            if C.get_last_error() != 234:  # ERROR_MORE_DATA
                raise C.WinError(C.get_last_error())
            capacity *= 2

    def _create(self, command, cwd, handles, log_offset, *, priority_class: int = 0):
        inherited = (W.HANDLE * len(handles))(*handles)
        jobs = (W.HANDLE * 1)(self._handle)
        size = C.c_size_t()
        _init_attrs(None, 2, 0, C.byref(size))
        if not size.value:
            raise C.WinError(C.get_last_error())
        attrs = C.create_string_buffer(size.value)
        _check(_init_attrs(attrs, 2, 0, C.byref(size)))
        try:
            _check(_update_attrs(attrs, 0, PROC_THREAD_ATTRIBUTE_JOB_LIST, jobs, C.sizeof(jobs), None, None))
            _check(_update_attrs(attrs, 0, PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
                                 inherited, C.sizeof(inherited), None, None))
            startup = StartupInfoEx()
            startup.StartupInfo.cb = C.sizeof(startup)
            startup.StartupInfo.dwFlags = STARTF_USESTDHANDLES
            startup.StartupInfo.hStdInput, startup.StartupInfo.hStdOutput = handles
            startup.StartupInfo.hStdError = handles[1]
            startup.lpAttributeList = C.addressof(attrs)
            result = ProcessInfo()
            line = C.create_unicode_buffer(subprocess.list2cmdline(command))
            flags = CREATE_NO_WINDOW | EXTENDED_STARTUPINFO_PRESENT | priority_class
            _check(_create_process(command[0], line, None, None, True, flags, None, cwd,
                                   C.byref(startup), C.byref(result)))
            _close_handle(result.hThread)
            return ManagedProcess(result.hProcess, result.dwProcessId, log_offset)
        finally:
            _delete_attrs(attrs)

    def close(self):
        with self._lock:
            while self._exiting:
                _close_handle(self._exiting.pop())
            if self._handle:
                _close_handle(self._handle)
                self._handle = None
