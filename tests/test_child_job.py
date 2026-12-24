import ctypes
import logging
import os
import shutil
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
# The same, but it stops where the tool has been started and has not been put into the job afterwards,
# and says the pid of the tool: there it is killed.
APP_STOPPED_AT_THE_START = """
import subprocess, sys
from sizeseekerweb import child_job
from sizeseekerweb.media_preview import run_tool

def stop(pid):
    print(pid, flush=True)
    sys.stdin.readline()

created, assign = subprocess.Popen.__init__, child_job._assign

def created_and_stopped(self, *args, **kwargs):
    created(self, *args, **kwargs)
    stop(self.pid)

def stopped_before_assigning(job, process):
    stop(process.pid)
    assign(job, process)

subprocess.Popen.__init__ = created_and_stopped
child_job._assign = stopped_before_assigning
run_tool(sys.argv[1:], 60)
"""
SLEEPING = [PYTHON, "-c", "import time; time.sleep(60)"]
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


# ---------------------------------------------------------------- from the very start
def in_job_when_created(monkeypatch, kernel32) -> list[bool]:
    """For each process started from now on: was it in the job when Popen returned?"""
    created, seen = subprocess.Popen.__init__, []

    def created_and_looked_at(self, *args, **kwargs):
        created(self, *args, **kwargs)
        seen.append(child_job._job is not None and in_job(kernel32, int(self._handle), child_job._job))

    monkeypatch.setattr(subprocess.Popen, "__init__", created_and_looked_at)
    return seen


def test_a_tool_is_in_the_job_from_its_start(monkeypatch, kernel32):
    from sizeseekerweb.media_preview import run_tool

    seen, assigned = in_job_when_created(monkeypatch, kernel32), []
    monkeypatch.setattr(child_job, "_job", None)  # also the very first one
    monkeypatch.setattr(child_job, "_assign", lambda job, process: assigned.append(process.pid))
    for _ in range(2):
        assert run_tool([PYTHON, "-c", "print(5)"], 30).stdout.strip() == b"5"
    assert seen == [True, True] and assigned == []  # not put there after the start


def test_tools_end_with_the_app_even_if_it_is_killed_right_after_starting_one(kernel32):
    # A tool put into the job only after its start outlived an app killed in between. That time is not
    # always short: Windows sometimes takes half a second to create ffmpeg, and if the app ends meanwhile,
    # the tool is even left suspended for good.
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(p or os.getcwd() for p in sys.path))
    with subprocess.Popen([PYTHON, "-c", APP_STOPPED_AT_THE_START, *SLEEPING], env=env,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as app:
        child = None
        try:
            child = kernel32.OpenProcess(TERMINATE | SYNCHRONIZE, False, int(app.stdout.readline()))
            assert child
            app.kill()  # where run_tool would go on
            app.wait(10)
            assert kernel32.WaitForSingleObject(child, 10_000) == WAIT_OBJECT_0
        finally:
            app.kill()
            if child:
                kernel32.TerminateProcess(child, 1)  # only if the test failed
                kernel32.CloseHandle(child)


def test_if_windows_cannot_start_a_tool_in_the_job_it_goes_there_right_after(monkeypatch, kernel32, caplog):
    from sizeseekerweb.media_preview import run_tool

    def refused(*args):
        raise OSError("refused")

    seen = in_job_when_created(monkeypatch, kernel32)
    monkeypatch.setattr(child_job, "_create_in_job", refused)
    monkeypatch.setattr(child_job, "_late", False)
    with caplog.at_level(logging.INFO):
        for _ in range(2):
            assert run_tool([PYTHON, "-c", "print(5)"], 30).stdout.strip() == b"5"
    assert seen == [True, True]
    assert [r.levelname for r in caplog.records] == ["INFO"] and "refused" in caplog.text


def test_arguments_reach_a_tool_as_they_are():
    from sizeseekerweb.media_preview import run_tool

    args = ["a b", "Fotos 😀 äöü", 'say "hi"', "back\\slash\\", "", "C:\\Ordner mit Leerzeichen\\"]
    result = run_tool([PYTHON, "-c", "import sys; print(ascii(sys.argv[1:]))", *args], 30)
    assert result.stdout.decode().strip() == ascii(args)


def test_a_tool_in_a_folder_with_spaces_and_umlauts_starts(tmp_path):
    from sizeseekerweb.media_preview import run_tool

    folder = tmp_path / "Prögramme mit Leerzeichen 😀"
    folder.mkdir()
    program = shutil.copy(os.path.join(os.environ["SystemRoot"], "System32", "cmd.exe"), folder)
    result = run_tool([program, "/d", "/c", "echo", "ok"], 30)
    assert (result.returncode, result.stdout.strip()) == (0, b"ok")


def test_a_tool_has_no_window():
    from sizeseekerweb.media_preview import run_tool

    # a console of its own (no other process in it), and that without a window
    code = ("import ctypes; k = ctypes.windll.kernel32; ids = (ctypes.c_ulong * 8)(); "
            "print(k.GetConsoleWindow(), k.GetConsoleProcessList(ids, 8))")
    assert run_tool([PYTHON, "-c", code], 30).stdout.split() == [b"0", b"1"]


def test_tools_are_created_with_the_flags_of_run_tool(monkeypatch):
    from sizeseekerweb.media_preview import BELOW_NORMAL_PRIORITY_CLASS, CREATE_NO_WINDOW, run_tool

    dll, flags = child_job._kernel32(), []
    create = dll.CreateProcessW

    def recorded(*args):
        flags.append(args[5])
        return create(*args)

    monkeypatch.setattr(dll, "CreateProcessW", recorded)
    run_tool([PYTHON, "-c", ""], 30)
    run_tool([PYTHON, "-c", ""], 30, stop=lambda: False)  # in the background
    low = BELOW_NORMAL_PRIORITY_CLASS
    assert [(f & CREATE_NO_WINDOW, f & low) for f in flags] == [(CREATE_NO_WINDOW, 0), (CREATE_NO_WINDOW, low)]


def test_a_tool_gets_no_other_handles():
    import msvcrt

    from sizeseekerweb.media_preview import run_tool

    read, write = os.pipe()
    handle = msvcrt.get_osfhandle(write)
    os.set_handle_inheritable(handle, True)  # as one of another start at the same time is
    code = f"import msvcrt, os\ntry:\n    os.write(msvcrt.open_osfhandle({handle}, 0), b'got it')\nexcept OSError:\n    pass"
    try:
        assert run_tool([PYTHON, "-c", code], 30).returncode == 0
    finally:
        os.close(write)
    with os.fdopen(read, "rb") as pipe:
        assert pipe.read() == b""


def test_explorer_stays_out_of_the_job(monkeypatch, kernel32, tmp_path):
    from sizeseekerweb import foreground, system
    from sizeseekerweb.media_preview import run_tool

    run_tool([PYTHON, "-c", ""], 30)  # the job is there
    real, started = subprocess.Popen, []

    def explorer(command):  # a harmless stand-in for the Explorer window
        started.append((command, real(SLEEPING)))
        return started[-1][1]

    monkeypatch.setattr(system.subprocess, "Popen", explorer)
    monkeypatch.setattr(foreground, "explorer_windows", dict)
    monkeypatch.setattr(foreground, "focus_explorer_async", lambda before, folder: None)
    try:
        system.reveal_in_explorer(str(tmp_path))
        [(command, process)] = started
        assert command == f'explorer "{tmp_path}"'
        assert not in_job(kernel32, int(process._handle), child_job._job)
    finally:
        for _command, process in started:
            process.kill()
            process.wait(10)
