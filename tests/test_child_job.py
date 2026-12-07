import ctypes
import logging
import os
import subprocess
import sys
import time
from ctypes import wintypes

import pytest

from sizeseekerweb import child_job

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="job objects are a Windows feature")

# The venv's python.exe only starts another python.exe: use that one, so that pids are the right ones.
PYTHON = sys._base_executable
CHILD = "import os, sys, time; print(os.getpid(), file=open(sys.argv[1], 'w'), flush=True); time.sleep(60)"
APP = "import sys; from sizeseekerweb.media_preview import run_tool; run_tool(sys.argv[1:], 60)"
TERMINATE, SYNCHRONIZE, WAIT_OBJECT_0 = 0x0001, 0x00100000, 0


@pytest.fixture
def kernel32():
    dll = ctypes.WinDLL("kernel32", use_last_error=True)
    dll.OpenProcess.argtypes, dll.OpenProcess.restype = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE
    dll.WaitForSingleObject.argtypes, dll.WaitForSingleObject.restype = [wintypes.HANDLE, wintypes.DWORD], wintypes.DWORD
    dll.TerminateProcess.argtypes, dll.TerminateProcess.restype = [wintypes.HANDLE, wintypes.UINT], wintypes.BOOL
    dll.CloseHandle.argtypes, dll.CloseHandle.restype = [wintypes.HANDLE], wintypes.BOOL
    dll.GetCurrentProcess.argtypes, dll.GetCurrentProcess.restype = [], wintypes.HANDLE
    dll.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
    dll.IsProcessInJob.restype = wintypes.BOOL
    return dll


def in_job(kernel32, process, job) -> bool:
    result = wintypes.BOOL()
    assert kernel32.IsProcessInJob(process, job, ctypes.byref(result))
    return bool(result.value)


def read_pid(path, app) -> int:
    deadline = time.time() + 30
    while time.time() < deadline:
        text = path.read_text() if path.exists() else ""
        if text.endswith("\n"):
            return int(text)
        assert app.poll() is None, "the stand-in for the app ended early"
        time.sleep(0.02)
    pytest.fail("the child did not start")


def test_tools_end_when_the_app_is_killed(tmp_path, kernel32):
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(p or os.getcwd() for p in sys.path))
    pid_file = tmp_path / "pid"
    app = subprocess.Popen([PYTHON, "-c", APP, PYTHON, "-c", CHILD, str(pid_file)], env=env)
    child = None
    try:
        # opened before the kill: the handle stays with this process even if its pid is used again
        child = kernel32.OpenProcess(TERMINATE | SYNCHRONIZE, False, read_pid(pid_file, app))
        assert child
        assert kernel32.WaitForSingleObject(child, 300) != WAIT_OBJECT_0  # runs as long as the app does
        app.kill()
        app.wait(10)
        assert kernel32.WaitForSingleObject(child, 10_000) == WAIT_OBJECT_0
    finally:
        app.kill()
        app.wait(10)
        if child:
            kernel32.TerminateProcess(child, 1)  # only if the test failed
            kernel32.CloseHandle(child)


def test_only_tied_processes_are_in_the_job(kernel32):
    tied, free = (subprocess.Popen([PYTHON, "-c", "import time; time.sleep(60)"]) for _ in range(2))
    try:
        child_job.tie(tied)
        job = child_job._job
        assert in_job(kernel32, int(tied._handle), job)
        assert not in_job(kernel32, int(free._handle), job)  # e.g. Explorer
        assert not in_job(kernel32, kernel32.GetCurrentProcess(), job)
        assert os.get_handle_inheritable(job) is False
    finally:
        for process in (tied, free):
            process.kill()
            process.wait(10)


def test_a_process_that_has_already_ended_is_no_problem(caplog):
    process = subprocess.Popen([PYTHON, "-c", ""])
    process.wait(30)
    child_job.tie(process)
    assert caplog.records == []


def test_without_a_job_object_the_app_goes_on_and_warns_once(monkeypatch, caplog):
    from sizeseekerweb.media_preview import run_tool

    def refused():
        raise OSError("refused")

    monkeypatch.setattr(child_job, "_job", None)
    monkeypatch.setattr(child_job, "_failed", False)
    monkeypatch.setattr(child_job, "_create_job", refused)
    with caplog.at_level(logging.INFO):
        for _ in range(2):
            assert run_tool([PYTHON, "-c", "print(5)"], 30).stdout.strip() == b"5"
    assert [r.levelname for r in caplog.records] == ["WARNING"] and "refused" in caplog.text
