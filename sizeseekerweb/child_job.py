"""Child processes that end with the app, even when the app is killed.

Windows does not end the children of a process. The tools of the app go into a
job object with "kill on close": the only handle of the job belongs to the app,
so Windows closes it - and ends everything in the job - whenever the app ends.

A process of :func:`tied` is in the job from its start: Windows creates it there.
One that :func:`tie` puts into the job after its start outlives an app that is
killed in between, and that time is not always short: Windows sometimes takes half
a second to start ffmpeg, and if the app ends meanwhile, the new process is even
left suspended for good.

The app itself is not in the job: the Explorer windows it opens must stay.
Without effect on other systems.
"""

from __future__ import annotations

import ctypes
import functools
import logging
import os
import subprocess
import sys
import threading
from ctypes import wintypes

log = logging.getLogger(__name__)

EXTENDED_LIMIT_INFORMATION = 9  # JobObjectExtendedLimitInformation
KILL_ON_JOB_CLOSE = 0x2000      # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
HANDLE_LIST = 0x20002           # PROC_THREAD_ATTRIBUTE_HANDLE_LIST: the only handles a process inherits
JOB_LIST = 0x2000D              # PROC_THREAD_ATTRIBUTE_JOB_LIST (Windows 10): its jobs from the start
EXTENDED_STARTUPINFO_PRESENT = 0x80000
STARTF_USESTDHANDLES = 0x100

_lock = threading.Lock()
_job: int | None = None  # open until the process ends
_failed = False
_late = False            # Windows did not create a process in the job (logged once)


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimits),
        ("IoInfo", ctypes.c_uint64 * 6),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _StartupInfoEx(ctypes.Structure):  # STARTUPINFOEXW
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
        ("lpReserved2", wintypes.LPVOID),
        ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
        ("lpAttributeList", wintypes.LPVOID),
    ]


class _ProcessInformation(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE),
        ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD),
        ("dwThreadId", wintypes.DWORD),
    ]


@functools.cache
def _kernel32():
    dll = ctypes.WinDLL("kernel32", use_last_error=True)  # own instance: signatures are not shared
    dll.CreateJobObjectW.argtypes = [wintypes.LPVOID, wintypes.LPCWSTR]
    dll.CreateJobObjectW.restype = wintypes.HANDLE
    dll.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    dll.SetInformationJobObject.restype = wintypes.BOOL
    dll.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    dll.AssignProcessToJobObject.restype = wintypes.BOOL
    dll.CloseHandle.argtypes = [wintypes.HANDLE]
    dll.CloseHandle.restype = wintypes.BOOL
    dll.InitializeProcThreadAttributeList.argtypes = [wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                                                      ctypes.POINTER(ctypes.c_size_t)]
    dll.InitializeProcThreadAttributeList.restype = wintypes.BOOL
    dll.UpdateProcThreadAttribute.argtypes = [wintypes.LPVOID, wintypes.DWORD, ctypes.c_size_t, wintypes.LPVOID,
                                              ctypes.c_size_t, wintypes.LPVOID, wintypes.LPVOID]
    dll.UpdateProcThreadAttribute.restype = wintypes.BOOL
    dll.DeleteProcThreadAttributeList.argtypes = [wintypes.LPVOID]
    dll.DeleteProcThreadAttributeList.restype = None
    dll.CreateProcessW.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.LPVOID, wintypes.LPVOID, wintypes.BOOL,
                                   wintypes.DWORD, wintypes.LPVOID, wintypes.LPCWSTR, ctypes.POINTER(_StartupInfoEx),
                                   ctypes.POINTER(_ProcessInformation)]
    dll.CreateProcessW.restype = wintypes.BOOL
    return dll


def _create_job() -> int:
    dll = _kernel32()
    job = dll.CreateJobObjectW(None, None)  # no security attributes: children do not inherit the handle
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    limits = _ExtendedLimits()
    limits.BasicLimitInformation.LimitFlags = KILL_ON_JOB_CLOSE
    if not dll.SetInformationJobObject(job, EXTENDED_LIMIT_INFORMATION, ctypes.byref(limits), ctypes.sizeof(limits)):
        error = ctypes.WinError(ctypes.get_last_error())
        dll.CloseHandle(job)
        raise error
    return job


def _the_job() -> int | None:
    """The job, made when it is first needed; None if Windows refuses it (then a warning, once)."""
    global _job
    try:
        with _lock:
            if _job is None:
                _job = _create_job()
            return _job
    except OSError as exc:
        _warn(exc)
        return None


def _warn(exc: OSError) -> None:
    global _failed
    with _lock:
        first, _failed = not _failed, True
    if first:
        log.warning("ffmpeg may keep running if the app is killed: %s", exc)


def _assign(job: int, process: subprocess.Popen) -> None:
    if not _kernel32().AssignProcessToJobObject(job, int(process._handle)):
        error = ctypes.WinError(ctypes.get_last_error())
        if process.poll() is None:  # one that has already ended cannot be assigned, and need not be
            raise error


def tie(process: subprocess.Popen) -> None:
    """End ``process`` together with the app. If that is not possible it only runs on as before."""
    if os.name != "nt":
        return
    job = _the_job()
    if job is None:
        return
    try:
        _assign(job, process)
    except OSError as exc:
        _warn(exc)


def _create_in_job(job: int, executable: str | None, command: str, flags: int, cwd: str | None,
                   std: tuple[int, int, int], inherited: list[int]) -> tuple[int, int, int]:
    """CreateProcessW like subprocess does it, with ``std`` as stdin, stdout and stderr and
    ``inherited`` as the only handles the process gets, but in ``job`` before it runs at all.

    (process handle, thread handle, pid); OSError if Windows refuses.
    """
    dll = _kernel32()
    size = ctypes.c_size_t()
    dll.InitializeProcThreadAttributeList(None, 2, 0, ctypes.byref(size))  # fails, but tells the size
    attributes = (ctypes.c_void_p * -(-size.value // ctypes.sizeof(ctypes.c_void_p)))()  # aligned for pointers
    if not dll.InitializeProcThreadAttributeList(attributes, 2, 0, ctypes.byref(size)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        handles = (wintypes.HANDLE * len(inherited))(*inherited)
        jobs = (wintypes.HANDLE * 1)(job)
        for attribute, value in ((HANDLE_LIST, handles), (JOB_LIST, jobs)):  # read by CreateProcessW, kept till then
            if not dll.UpdateProcThreadAttribute(attributes, 0, attribute, value, ctypes.sizeof(value), None, None):
                raise ctypes.WinError(ctypes.get_last_error())
        startup = _StartupInfoEx(cb=ctypes.sizeof(_StartupInfoEx), dwFlags=STARTF_USESTDHANDLES,
                                 hStdInput=std[0], hStdOutput=std[1], hStdError=std[2],
                                 lpAttributeList=ctypes.addressof(attributes))
        created = _ProcessInformation()
        if not dll.CreateProcessW(executable, ctypes.create_unicode_buffer(command), None, None, True,
                                  flags | EXTENDED_STARTUPINFO_PRESENT, None, cwd,
                                  ctypes.byref(startup), ctypes.byref(created)):
            raise ctypes.WinError(ctypes.get_last_error())
        return created.hProcess, created.hThread, created.dwProcessId
    finally:
        dll.DeleteProcThreadAttributeList(attributes)


class _StartedInJob:
    """For a subprocess.Popen class, see :func:`tied`. Takes over the start of the process from
    subprocess where that is plain: a list of arguments, stdin, stdout and stderr given, no shell,
    no environment or STARTUPINFO of its own. Otherwise, or if Windows refuses, as before."""

    def _execute_child(self, args, executable, preexec_fn, close_fds, pass_fds, cwd, env, startupinfo,
                       creationflags, shell, p2cread, p2cwrite, c2pread, c2pwrite, errread, errwrite, *rest):
        global _late
        job = _the_job()
        std = (p2cread, c2pwrite, errwrite)
        refused = None
        if (job is not None and isinstance(args, (list, tuple)) and close_fds and -1 not in std
                and not (shell or env is not None or startupinfo is not None or pass_fds)):
            command = subprocess.list2cmdline(args)
            program = None if executable is None else os.fsdecode(executable)
            folder = None if cwd is None else os.fsdecode(cwd)
            sys.audit("subprocess.Popen", program, command, folder, env)
            try:
                process, thread, pid = _create_in_job(job, program, command, creationflags, folder, std,
                                                      self._filter_handle_list([int(h) for h in std]))
            except OSError as exc:
                refused = exc
            else:
                self._close_pipe_fds(p2cread, p2cwrite, c2pread, c2pwrite, errread, errwrite)
                self._child_created = True
                self._handle = subprocess.Handle(process)
                self.pid = pid
                _kernel32().CloseHandle(thread)
                return
        super()._execute_child(args, executable, preexec_fn, close_fds, pass_fds, cwd, env, startupinfo,
                               creationflags, shell, p2cread, p2cwrite, c2pread, c2pwrite, errread, errwrite, *rest)
        if job is None:  # warned
            return
        if refused is not None:
            with _lock:
                first, _late = not _late, True
            if first:
                log.info("%s goes into the job only after its start: %s", os.path.basename(str(args[0])), refused)
        tie(self)


@functools.cache
def tied(popen: type[subprocess.Popen]) -> type[subprocess.Popen]:
    """``popen`` (subprocess.Popen or a subclass of it), but Windows creates its processes in the
    job. If it cannot, they go there right after their start (:func:`tie`)."""
    if os.name != "nt":
        return popen
    return type(f"Tied{popen.__name__}", (_StartedInJob, popen), {})
