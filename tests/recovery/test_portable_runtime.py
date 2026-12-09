"""Windows portable runtime record locking and process liveness tests."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
import subprocess
import sys
from threading import Event
import time

import pytest

pytestmark = pytest.mark.skipif(os.name != "nt", reason="requires Windows portable runtime")


def test_status_reader_serializes_replacement(tmp_path, monkeypatch):
    import win32file
    from upload_platform import portable

    path = tmp_path / "server.json"
    previous = {"pid": 10}
    current = {"pid": 20}
    path.write_text(json.dumps(previous), encoding="utf-8")
    opened, release, writing = Event(), Event(), Event()
    read_file = win32file.ReadFile

    def slow_read(handle, size):
        opened.set()
        assert release.wait(10)
        return read_file(handle, size)

    def publish():
        writing.set()
        return portable.publish_record(path, current)

    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=2) as pool:
        patch.setattr(win32file, "ReadFile", slow_read)
        reading = pool.submit(portable.read_record, path)
        assert opened.wait(5)
        writer = pool.submit(publish)
        try:
            assert writing.wait(5)
            time.sleep(0.5)
            assert not writer.done()
        finally:
            release.set()
        assert reading.result() == previous
        assert writer.result() == 0  # our own reader never caused a failed replace
    assert portable.read_record(path) == current


def test_role_exits_during_image_query(monkeypatch, tmp_path):
    import pywintypes
    import win32process
    from upload_platform.domain.core import Problem
    from upload_platform.portable import live_process, process_creation

    with subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE
    ) as child:
        record = {
            "pid": child.pid,
            "creation_time": process_creation(child._handle),
            "bundle": str(tmp_path),
        }

        def denied(*_):
            raise pywintypes.error(5, "GetModuleFileNameEx", "access denied")

        monkeypatch.setattr(win32process, "GetModuleFileNameEx", denied)
        with pytest.raises(Problem, match="无法核验"):
            live_process(record)

        def exiting(*_):
            child.stdin.close()
            child.wait(timeout=5)
            denied()

        monkeypatch.setattr(win32process, "GetModuleFileNameEx", exiting)
        assert not live_process(record)
