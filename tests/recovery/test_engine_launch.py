"""Direct executable launch uses the same suspended-create and Job containment as Fake."""

from contextlib import contextmanager
import json
import ctypes
from ctypes import wintypes
import gc
import multiprocessing
import os
import sys
import time

import pytest
import pywintypes
import win32api
import win32con
import win32event
import win32file
import win32job
import win32process

from upload_platform.domain.core import Problem, uid
from upload_platform.infrastructure.windows import JobHost


@contextmanager
def lock_engine_image(image):
    """Deny CreateProcess read access to a test-owned copy of the engine."""
    handle = win32file.CreateFile(
        str(image), win32con.GENERIC_READ, 0, None, win32con.OPEN_EXISTING, 0, None
    )
    try:
        yield
    finally:
        handle.Close()


def measure_stderr_open_failures(directory):
    get_count = ctypes.WinDLL("kernel32", use_last_error=True).GetProcessHandleCount
    get_count.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    get_count.restype = wintypes.BOOL
    current = int(win32api.GetCurrentProcess())

    def count():
        gc.collect()
        value = wintypes.DWORD()
        if not get_count(current, ctypes.byref(value)):
            raise ctypes.WinError(ctypes.get_last_error())
        return value.value

    command = [sys.executable, "-c", "import sys; print(sys.stdin.readline().strip(), flush=True)"]

    def echo(name):
        saved = []
        host = JobHost(
            {
                "job_name": "Local\\UploadPlatform-test-" + uid(),
                "stderr_path": str(directory / name),
            },
            saved.append,
            command=command,
        )
        try:
            host.send({"probe": name})
            assert json.loads(host.messages.get(timeout=10)) == {"probe": name}
            assert win32event.WaitForSingleObject(host.process, 10000) == win32event.WAIT_OBJECT_0
            deadline = time.monotonic() + 5
            while host.active_count() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert host.active_count() == 0 and len(saved) == 1
            return win32process.GetExitCodeProcess(host.process)
        finally:
            if not host.exited() or host.active_count():
                host.stop()
            host.close()

    assert echo("warmup.log") == 0
    missing = directory / "missing-parent" / "stderr.log"
    name = "Local\\UploadPlatform-test-" + uid()
    job = win32job.CreateJobObject(None, name)
    points, saved, counts = [], [], []
    try:
        counts.append(count())
        for _ in range(5):
            with pytest.raises(FileNotFoundError) as failure:
                JobHost(
                    {"job_name": name, "stderr_path": str(missing)},
                    saved.append,
                    points.append,
                    command=command,
                )
            assert failure.value.filename == str(missing)
            del failure
            counts.append(count())
        created = win32job.QueryInformationJobObject(
            job, win32job.JobObjectBasicAccountingInformation
        )["TotalProcesses"]
    finally:
        job.Close()
    result = dict(
        handles=counts,
        created_points=points.count("after_create"),
        saved_identities=len(saved),
        job_processes=created,
        echo_exit=echo("valid.log"),
    )
    (directory / "handle-probe.json").write_text(json.dumps(result), encoding="utf-8")


def test_stderr_open_failure_does_not_leak_windows_handles(tmp_path):
    process = multiprocessing.get_context("spawn").Process(
        target=measure_stderr_open_failures, args=(tmp_path,)
    )
    process.start()
    try:
        process.join(timeout=45)
        assert process.exitcode == 0
    finally:
        if process.is_alive():
            process.terminate()
            process.join()
        process.close()
    result = json.loads((tmp_path / "handle-probe.json").read_bytes())
    print("five stderr-open failures", json.dumps(result))
    assert result["created_points"] == result["saved_identities"] == result["job_processes"] == 0
    assert result["echo_exit"] == 0
    assert result["handles"] == [result["handles"][0]] * 6


@pytest.mark.parametrize(
    "point", ["second_pipe", "terminal_dup", "private_pipe", "private_log_stream"]
)
def test_partial_launch_releases_descriptors_and_job(tmp_path, monkeypatch, point):
    import msvcrt

    name = "Local\\UploadPlatform-test-" + uid()
    execution = {
        "job_name": name,
        "stderr_path": str(tmp_path / "stderr.log"),
        "engine_build_id": "fixture",
    }
    failure = OSError("injected " + point)
    descriptors, processes = [], []
    pipe, open_fd, fdopen = os.pipe, os.open, os.fdopen
    pipe_calls = 0

    def allocate_pipe():
        nonlocal pipe_calls
        pipe_calls += 1
        if (pipe_calls, point) in ((2, "second_pipe"), (3, "private_pipe")):
            raise failure
        ends = pipe()
        descriptors.extend(ends)
        return ends

    def open_log(*args):
        fd = open_fd(*args)
        descriptors.append(fd)
        return fd

    def wrap_stream(fd, mode, **kwargs):
        if point == "private_log_stream" and mode == "wb":
            raise failure
        return fdopen(fd, mode, **kwargs)

    def fail_dup(fd):
        raise failure

    def persist(value):
        processes.append(win32api.OpenProcess(0x00100000, False, value["pid"]))

    try:
        with monkeypatch.context() as patch, pytest.raises(OSError) as caught:
            patch.setattr(os, "pipe", allocate_pipe)
            patch.setattr(os, "open", open_log)
            patch.setattr(os, "fdopen", wrap_stream)
            if point == "terminal_dup":
                patch.setattr(os, "dup", fail_dup)
            JobHost(execution, persist, terminal_stderr=point == "terminal_dup")
        # Keep the exception (and constructor frame) alive while checking explicit cleanup.
        assert caught.value is failure
        assert len(processes) == int(point == "private_log_stream")
        for process in processes:
            assert win32event.WaitForSingleObject(process, 10000) == win32event.WAIT_OBJECT_0
        for fd in descriptors:
            with pytest.raises(OSError):
                msvcrt.get_osfhandle(fd)
        with pytest.raises(pywintypes.error) as absent:
            win32job.OpenJobObject(0x0004, False, name)
        assert absent.value.winerror == 2
    finally:
        for process in processes:
            process.Close()


def test_direct_engine_arguments_and_persist_before_execution(tmp_path):
    marker = tmp_path / "started.json"
    arguments = ["中文 空格", 'quoted"value', "a&b|c;$(echo ignored)", "tail\\", ""]
    execution = {
        "job_name": "Local\\UploadPlatform-test-" + uid(),
        "stderr_path": str(tmp_path / "stderr.log"),
    }
    saved = []

    def persist(value):
        assert not marker.exists(), "the process must remain suspended until identity is saved"
        assert value["assigned"] and value["pid"] and value["creation_time"]
        saved.append(value)

    program = (
        "import json,sys; from pathlib import Path; "
        "Path(sys.argv[1]).write_text('started',encoding='utf-8'); "
        "print(json.dumps(sys.argv[2:]),flush=True)"
    )
    host = JobHost(
        execution, persist, command=[sys.executable, "-c", program, str(marker), *arguments]
    )
    try:
        assert json.loads(host.messages.get(timeout=15)) == arguments
        assert win32event.WaitForSingleObject(host.process, 15000) == win32event.WAIT_OBJECT_0
        deadline = time.monotonic() + 5
        while host.active_count() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert host.active_count() == 0
        assert marker.read_text(encoding="utf-8") == "started"
        assert len(saved) == 1
    finally:
        if not host.exited() or host.active_count():
            host.stop()
        host.close()


@pytest.mark.parametrize(
    "command", [[], "python -c print(1)", ["python.exe"], [sys.executable, "bad\x00argument"]]
)
def test_invalid_engine_command_never_creates_process(tmp_path, command):
    with pytest.raises(Problem, match="绝对可执行路径"):
        JobHost(
            {"stderr_path": str(tmp_path / "stderr.log")},
            lambda _: pytest.fail("started"),
            command=command,
        )
    assert not (tmp_path / "stderr.log").exists()


def test_hidden_host_has_no_console_and_bounds_output(tmp_path):
    host = JobHost(
        {
            "job_name": "Local\\UploadPlatform-test-" + uid(),
            "stderr_path": str(tmp_path / "stderr.log"),
        },
        lambda _: None,
        command=[
            sys.executable,
            "-c",
            "import ctypes; print(ctypes.windll.kernel32.GetConsoleWindow(),flush=True); print('x'*1024,flush=True)",
        ],
        output_limit=128,
        output_queue_size=4,
    )
    try:
        assert host.messages.get(timeout=10).strip() == "0"
        assert win32event.WaitForSingleObject(host.process, 10000) == win32event.WAIT_OBJECT_0
        host.reader.join(timeout=5)
        assert host.protocol_overflow
    finally:
        if not host.exited() or host.active_count():
            host.stop()
        host.close()
