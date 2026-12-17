"""Child processes that end with the app, even when the app is killed.

Windows does not end the children of a process. :func:`tie` puts a child into a
job object with "kill on close": the only handle of the job belongs to the app,
so Windows closes it - and ends everything in the job - whenever the app ends.

The app itself is not in the job: the Explorer windows it opens must stay.
Without effect on other systems.
"""

from __future__ import annotations

import ctypes
import functools
import logging
import os
import subprocess
import threading
from ctypes import wintypes

log = logging.getLogger(__name__)

EXTENDED_LIMIT_INFORMATION = 9  # JobObjectExtendedLimitInformation
KILL_ON_JOB_CLOSE = 0x2000      # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE

_lock = threading.Lock()
_job: int | None = None  # open until the process ends
_failed = False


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


def _assign(job: int, process: subprocess.Popen) -> None:
    if not _kernel32().AssignProcessToJobObject(job, int(process._handle)):
        error = ctypes.WinError(ctypes.get_last_error())
        if process.poll() is None:  # one that has already ended cannot be assigned, and need not be
            raise error


def tie(process: subprocess.Popen) -> None:
    """End ``process`` together with the app. If that is not possible it only runs on as before."""
    global _job, _failed
    if os.name != "nt":
        return
    try:
        with _lock:
            if _job is None:
                _job = _create_job()
        _assign(_job, process)
    except OSError as exc:
        with _lock:
            first, _failed = not _failed, True
        if first:
            log.warning("ffmpeg may keep running if the app is killed: %s", exc)
