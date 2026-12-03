from contextlib import closing, contextmanager
from concurrent.futures import ThreadPoolExecutor
from functools import partial
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
from threading import Event
import time
from uuid import uuid4
from zipfile import ZipFile

import httpx
import pytest

from test_cli_server_worker import wait_until
from upload_platform.application.submissions import version
from upload_platform.portable import ADDRESS, Portable, existing_deployment

pytestmark = pytest.mark.skipif(
    os.name != "nt" or not os.getenv("UPLOAD_PLATFORM_TEST_PORTABLE_ZIP"),
    reason="requires the final portable Windows ZIP",
)


def extract(zip_path, destination):
    with ZipFile(zip_path) as archive:
        assert archive.testzip() is None
        assert not any(n.lower().endswith((".mp4", ".sqlite3", ".log")) for n in archive.namelist())
        archive.extractall(destination)
    (bundle,) = destination.iterdir()
    return bundle


def database_identity(data):
    uri = (data / "core/core.sqlite3").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        return db.execute(
            "SELECT version, deployment_id FROM schema_version WHERE id='core'"
        ).fetchone()


def test_status_reader_serializes_replacement(tmp_path, monkeypatch):
    import win32file
    from upload_platform import portable

    path = tmp_path / "server.json"
    previous = {"pid": 10}
    current = {"pid": 20}
    path.write_text(json.dumps(previous))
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
    import sys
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


@pytest.fixture
def portable_case(tmp_path, monkeypatch):
    with socket.socket() as probe:
        try:
            probe.bind(("127.0.0.1", 8765))
        except OSError:
            pytest.skip("existing service owns port 8765")
    bundle = extract(os.environ["UPLOAD_PLATFORM_TEST_PORTABLE_ZIP"], tmp_path / "新 包")
    assert not list(bundle.glob("*.cmd")) and not (bundle / "Start.ps1").exists()
    assert not list(bundle.rglob("portable_window.*"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "用户设置"))
    system = Path(os.environ["SystemRoot"])
    monkeypatch.setenv("PATH", os.pathsep.join([str(system / "System32"), str(system)]))
    manager = Portable.for_user(bundle)
    data = tmp_path / "上传 数据"

    def command(action, path=data, expected=None, code=0, *, from_bundle=bundle):
        args = [
            str(from_bundle / "runtime/python.exe"),
            "-B",
            "-X",
            "utf8",
            "-m",
            "upload_platform.portable_control",
            action,
            "--bundle",
            str(from_bundle),
            "--data-dir",
            str(path),
        ]
        if expected is not None:
            args += ["--expected-deployment", expected]
        result = subprocess.run(
            args,
            capture_output=True,
            encoding="utf-8",
            timeout=100,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        value = json.loads(result.stdout)
        with (tmp_path / "commands.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps([action, result.returncode, value], ensure_ascii=False) + "\n")
        assert result.returncode == code and not result.stderr, (
            result.returncode,
            value,
            result.stderr,
        )
        assert value["ok"] == (code == 0) and value["version"] == 1
        assert Path(value["control_log"]).is_file() and value["log_dir"] == str(path / "logs")
        return value

    try:
        yield manager, data, command
    finally:
        # Only drain a deployment with an actual record in this fixture's private launcher home.
        for role in ("worker", "server"):
            record = manager.record_path(role)
            if record.exists():
                saved = json.loads(record.read_text(encoding="utf-8"))
                target = Path(saved["data"])
                if target.is_relative_to(tmp_path) and manager.record(
                    role, saved["deployment_id"], target
                ):
                    command("stop", target, saved["deployment_id"])
                    break


@pytest.mark.skipif(not os.getenv("UPLOAD_PLATFORM_TEST_CHROME"), reason="requires Chrome")
def test_headless_lifecycle(portable_case, tmp_path, work_factory):
    import win32gui
    import win32process
    from playwright.sync_api import sync_playwright

    manager, data, command = portable_case
    other = tmp_path / "另一个工作区"
    other_id = command("start", other)["deployment_id"]
    assert command("stop", other, other_id)["status"] == "stopped"
    first = command("start")
    deployment = first["deployment_id"]
    assert first["status"] == "started" and first["started_roles"] == ["server", "worker"]
    server, worker = (manager.record(role, deployment, data) for role in ("server", "worker"))
    assert any(
        w["id"] == worker["worker_id"] and w["active"]
        for w in manager.health(deployment)["workers"]
    )
    visible = []
    win32gui.EnumWindows(
        lambda handle, _: (
            visible.append(win32process.GetWindowThreadProcessId(handle)[1])
            if win32gui.IsWindowVisible(handle)
            else None
        ),
        None,
    )
    assert not {server["pid"], worker["pid"]}.intersection(visible)
    again = command("start", expected=deployment)
    assert again["status"] == "reused" and again["started_roles"] == []
    assert [manager.record(r, deployment, data) for r in ("server", "worker")] == [server, worker]
    for action in ("start", "stop"):
        conflict = command(action, other, other_id, 4)
        owner = conflict["conflict"]
        assert Path(owner["bundle"]) == manager.bundle and Path(owner["data_dir"]) == data
        assert owner["deployment_id"] == deployment
        assert command(action, expected=other_id, code=3)["code"] == "portable_binding"
    assert command("stop", code=2)["code"] == "invalid_arguments"
    assert existing_deployment(other / "core/core.sqlite3") == other_id
    headers = {"X-Upload-Platform-Client": "cli-v1", "X-Upload-Platform-Deployment": deployment}
    with httpx.Client(base_url=ADDRESS + "/api/v1", headers=headers, trust_env=False) as client:

        def submit(seconds):
            directory, _ = work_factory(duration=seconds)
            manifest = directory / "upload.yaml"
            response = client.post(
                "/submissions",
                headers={"Idempotency-Key": str(uuid4())},
                json={
                    "manifest_path": str(manifest),
                    "asset_root": str(directory),
                    "expected_version": version(manifest.read_bytes()),
                },
            )
            response.raise_for_status()
            return response.json()["task_ids"][0]

        def status(task):
            return client.get("/tasks/" + task).json()["status"]

        with sync_playwright() as runner:
            browser = runner.chromium.launch(
                executable_path=os.environ["UPLOAD_PLATFORM_TEST_CHROME"]
            )
            page = browser.new_page()
            page.goto(ADDRESS + "/embed/app/overview?deployment=" + deployment)
            page.get_by_role("heading", name="概览").wait_for()
            original = submit(6)
            wait_until(lambda: status(original) == "RUNNING")
            browser.close()
        wait_until(lambda: status(original) == "SUCCEEDED")
        draining = submit(10)
        wait_until(lambda: status(draining) == "RUNNING")
        with client.stream("GET", f"/tasks/{draining}/events/stream") as events:
            events.raise_for_status()
            assert command("stop", expected=deployment)["status"] == "stopped"
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 8765))
    assert command("stop", expected=deployment)["status"] == "already_stopped"
    assert command("start", expected=deployment)["deployment_id"] == deployment
    for task in (original, draining):
        detail = manager.diagnostics("tasks/" + task)
        assert detail["status"] == "SUCCEEDED" and detail["attempt_count"] == 1
    original_server = manager.record("server", deployment, data)
    manager.marker(manager.record("worker", deployment, data)["token"]).touch()
    wait_until(lambda: manager.record("worker", deployment, data) is None)
    repair = command("start", expected=deployment)
    assert repair["status"] == "repaired" and repair["started_roles"] == ["worker"]
    assert manager.record("server", deployment, data) == original_server
    assert command("stop", expected=deployment)["status"] == "stopped"


def test_role_record_contention(portable_case, tmp_path):
    import win32con
    import win32file

    manager, _, run = portable_case
    # Match the v12 launcher's default workspace layout beside the extracted distribution.
    data = tmp_path / "mumu_lbcut_tool_dev" / "upload-platform"
    command = partial(run, path=data)
    first = command("start")
    deployment = first["deployment_id"]
    assert first["status"] == "started" and first["started_roles"] == ["server", "worker"]
    records = {r: manager.record_path(r).read_bytes() for r in ("server", "worker")}
    conflict = command("start", path=tmp_path / "其他工作区", code=4)
    assert conflict["code"] == "portable_conflict"
    assert conflict["conflict"]["deployment_id"] == deployment
    assert Path(conflict["conflict"]["data_dir"]) == data
    assert all(manager.record_path(r).read_bytes() == content for r, content in records.items())
    assert command("stop", expected=deployment)["status"] == "stopped"

    for role in ("server", "worker"):
        path = manager.record_path(role)
        log = data / "logs" / f"{role}.log"
        offset = log.stat().st_size
        # A normal Windows reader allows other readers, but denies delete/replace.
        with ThreadPoolExecutor(max_workers=1) as pool:
            with path.open("rb"):
                launch = pool.submit(command, "start", expected=deployment)
                wait_until(lambda: next(path.parent.glob(f".{path.name}-*.tmp"), None))
                time.sleep(0.8)
                assert not launch.done()
            assert launch.result()["status"] == "started"
        with log.open("rb") as stream:
            stream.seek(offset)
            assert "原子替换成功" in stream.read().decode("utf-8")
        record = manager.record(role, deployment, data)
        assert record and record["role"] == role
        assert command("stop", expected=deployment)["status"] == "stopped"

        original = path.read_bytes()
        with path.open("rb"):
            failure = command("start", expected=deployment, code=1)
        assert failure["code"] == "portable_state_file"
        message = failure["message"]
        assert path.name in message and str(path.parent).lower() in message.lower()
        assert any(f"WinError {n}]" in message for n in (5, 32, 33))
        assert "已重试 20 次" in message and "原文件未替换" in message
        assert message in log.read_text(encoding="utf-8")
        last_control = Path(failure["control_log"]).read_text(encoding="utf-8").splitlines()[-1]
        assert json.loads(last_control)["message"] == message
        assert path.read_bytes() == original and not list(path.parent.glob(f".{path.name}-*.tmp"))
        assert all(manager.record(r, deployment, data) is None for r in ("server", "worker"))
    path = manager.record_path("server")
    original = path.read_bytes()
    handle = win32file.CreateFile(
        str(path), win32con.GENERIC_READ, 0, None, win32con.OPEN_EXISTING, 0, None
    )
    try:
        denied = command("start", expected=deployment, code=1)
    finally:
        handle.Close()
    assert denied["code"] == "portable_state_file" and "读取进程记录" in denied["message"]
    assert "WinError 32]" in denied["message"] and "已重试 20 次" in denied["message"]
    assert path.read_bytes() == original
    assert command("start", expected=deployment)["status"] == "started"
    assert command("stop", expected=deployment)["status"] == "stopped"


@pytest.mark.parametrize("boundary", ["before_commit", "before_publish", "before_config"])
def test_first_start_retries_after_process_exit(portable_case, boundary):
    manager, data, command = portable_case
    script = """
import os, sys
from pathlib import Path
from sqlalchemy import event
from sqlalchemy.engine import Engine
from upload_platform import portable, portable_control
boundary = sys.argv.pop(1)
def crash(*args, **kwargs):
    os._exit(76)
if boundary == "before_commit":
    event.listen(Engine, "commit", crash)
elif boundary == "before_publish":
    Path.rename = crash
else:
    portable.save_json = crash
sys.exit(portable_control.main())
"""
    result = subprocess.run(
        [
            str(manager.bundle / "runtime/python.exe"),
            "-B",
            "-X",
            "utf8",
            "-c",
            script,
            boundary,
            "start",
            "--bundle",
            str(manager.bundle),
            "--data-dir",
            str(data),
        ],
        capture_output=True,
        timeout=30,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    assert result.returncode == 76, (result.stdout, result.stderr)
    final_db = data / "core/core.sqlite3"
    staged_db = data / ".upload-platform-initializing/core.sqlite3"
    assert final_db.exists() == (boundary == "before_config")
    original = None
    if boundary != "before_commit":
        original = existing_deployment(final_db if final_db.exists() else staged_db)
    started = command("start")
    deployment = started["deployment_id"]
    assert started["status"] == "started" and existing_deployment(final_db) == deployment
    if original is not None:
        assert deployment == original
    assert not staged_db.parent.exists()
    assert command("stop", expected=deployment)["status"] == "stopped"


def test_legacy_empty_logs_retry_and_foreign_files(portable_case):
    _, data, command = portable_case
    logs = data / "logs"
    logs.mkdir(parents=True)
    for rel in [
        "logs/previous.log",
        ".upload-platform-initializing/notes.txt",
        ".upload-platform-initializing/core.sqlite3-wal",
    ]:
        other = logs.parent.parent / ("foreign-" + Path(rel).name)
        sentinel = other / rel
        sentinel.parent.mkdir(parents=True)
        sentinel.write_bytes(b"preserve")
        assert command("start", other, code=1)["code"] == "portable_startup"
        assert sentinel.read_bytes() == b"preserve" and not (other / "core").exists()
    deployment = command("start")["deployment_id"]
    assert existing_deployment(data / "core/core.sqlite3") == deployment
    assert command("stop", expected=deployment)["status"] == "stopped"


def test_startup_faults_preserve_data_and_port_owner(portable_case):
    manager, data, command = portable_case
    database = data / "core/core.sqlite3"
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 8765))
        listener.listen()
        assert command("start", code=4)["code"] == "portable_port"
        assert not database.exists()
    manifest = json.loads((manager.bundle / "release.json").read_text())
    caps = manager.bundle / "engines" / manifest["engine_build_id"] / "capabilities.json"
    original = caps.read_bytes()
    try:
        caps.write_text('{"engine_build_id": "other"}')
        assert command("start", code=1)["code"] == "portable_engine"
        caps.unlink()
        assert command("start", code=1)["code"] == "portable_engine"
    finally:
        caps.write_bytes(original)
    database.parent.mkdir(parents=True)
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("CREATE TABLE schema_version (id, version, deployment_id)")
        conn.execute("INSERT INTO schema_version VALUES ('core', 1, NULL)")
    original_db = database.read_bytes()
    assert command("start", code=1)["code"] == "portable_database"
    assert database.read_bytes() == original_db
    database.rename(data.parent / "old.sqlite3")
    database.parent.rmdir()
    worker_log = data / "logs/worker.log"
    # Start once successfully so this is a recognized workspace before injecting a log failure.
    deployment = command("start")["deployment_id"]
    command("stop", expected=deployment)
    worker_log.rename(worker_log.with_suffix(".saved"))
    worker_log.mkdir()
    assert command("start", expected=deployment, code=1)["code"] == "portable_process"
    assert manager.record("server", deployment, data) is None
    worker_log.rmdir()
    assert command("start", expected=deployment)["status"] == "started"
    command("stop", expected=deployment)
    database.rename(database.with_suffix(".saved"))
    assert "原数据库丢失" in command("start", expected=deployment, code=1)["message"]
    assert not database.exists()


@pytest.mark.skipif(
    not os.getenv("UPLOAD_PLATFORM_TEST_PREVIOUS_SCHEMA_ZIP"),
    reason="requires the previous headless ZIP with an incompatible database format",
)
def test_switch_database_format_keeps_old_work(portable_case, tmp_path, work_factory):
    manager, new_data, command = portable_case
    old = extract(os.environ["UPLOAD_PLATFORM_TEST_PREVIOUS_SCHEMA_ZIP"], tmp_path / "旧 包")
    old_data = tmp_path / "旧 数据"

    @contextmanager
    def running(bundle, data, expected=None):
        started = command("start", data, expected, from_bundle=bundle)
        deployment = started["deployment_id"]
        try:
            assert started["status"] == "started"
            schema, stored = database_identity(data)
            assert deployment == stored
            headers = {
                "X-Upload-Platform-Client": "cli-v1",
                "X-Upload-Platform-Deployment": deployment,
            }
            with httpx.Client(
                base_url=ADDRESS + "/api/v1", headers=headers, trust_env=False
            ) as api:
                yield deployment, schema, api
        finally:
            assert command("stop", data, deployment, from_bundle=bundle)["status"] == "stopped"

    with running(old, old_data) as (old_id, old_schema, api):
        directory, _ = work_factory()
        manifest = directory / "upload.yaml"
        response = api.post(
            "/submissions",
            headers={"Idempotency-Key": str(uuid4())},
            json={
                "manifest_path": str(manifest),
                "asset_root": str(directory),
                "expected_version": version(manifest.read_bytes()),
            },
        )
        response.raise_for_status()
        (task_id,) = response.json()["task_ids"]
        wait_until(lambda: api.get(f"/tasks/{task_id}").json()["status"] == "SUCCEEDED")

    refused = command("start", old_data, expected=old_id, code=1)
    assert refused["code"] == "portable_database"
    with running(manager.bundle, new_data) as (new_id, new_schema, api):
        assert new_schema != old_schema
        assert new_id != old_id
        assert api.get(f"/tasks/{task_id}").status_code == 404
    with running(old, old_data, old_id) as (restored_id, restored_schema, api):
        assert (restored_id, restored_schema) == (old_id, old_schema)
        detail = api.get(f"/tasks/{task_id}")
        detail.raise_for_status()
        assert detail.json()["status"] == "SUCCEEDED" and detail.json()["attempt_count"] == 1

    evidence = {
        "old_bundle": old.name,
        "new_bundle": manager.bundle.name,
        "old_schema": old_schema,
        "new_schema": new_schema,
        "old_deployment": restored_id,
        "new_deployment": new_id,
        "refusal": refused["code"],
        "restored_task": task_id,
    }
    (tmp_path / "switch-result.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")


@pytest.mark.skipif(
    not os.getenv("UPLOAD_PLATFORM_TEST_LEGACY_ZIP"), reason="requires previous window-based ZIP"
)
def test_new_command_stops_closed_legacy_window(portable_case, tmp_path):
    import win32con
    import win32event
    import win32gui
    import win32process
    import win32service

    manager, data, command = portable_case
    old = extract(os.environ["UPLOAD_PLATFORM_TEST_LEGACY_ZIP"], tmp_path / "旧 包")
    schema_query = (
        "from upload_platform.infrastructure.database import SCHEMA_VERSION; print(SCHEMA_VERSION)"
    )
    formats = [
        int(subprocess.check_output([str(b / "runtime/python.exe"), "-B", "-c", schema_query]))
        for b in (old, manager.bundle)
    ]
    if formats[0] != formats[1]:
        pytest.skip("the legacy-window scenario requires two bundles with the same database format")
    desktop_name = "Upload-legacy-test-" + uuid4().hex
    desktop = win32service.CreateDesktop(desktop_name, 0, win32con.GENERIC_ALL, None)
    startup = win32process.STARTUPINFO()
    startup.lpDesktop = desktop_name
    args = [
        str(old / "runtime/pythonw.exe"),
        "-B",
        "-X",
        "utf8",
        "-m",
        "upload_platform.portable_window",
        "--bundle",
        str(old),
        "--data-dir",
        str(data),
    ]
    try:
        handle, thread, pid, _ = win32process.CreateProcess(
            None, subprocess.list2cmdline(args), None, None, False, 0, None, str(old), startup
        )
        thread.Close()
        try:
            wait_until(lambda: manager.record_path("worker").exists())
            stored_format, deployment = database_identity(data)
            assert stored_format == formats[1]
            wait_until(lambda: any(row["active"] for row in manager.health(deployment)["workers"]))
            window = next(
                hwnd
                for hwnd in desktop.EnumDesktopWindows()
                if win32gui.GetClassName(hwnd) == "FileUploadPlatformPortable"
                and win32process.GetWindowThreadProcessId(hwnd)[1] == pid
            )
            win32gui.PostMessage(window, win32con.WM_CLOSE, 0, 0)
            assert win32event.WaitForSingleObject(handle, 15000) == win32event.WAIT_OBJECT_0
            assert any(row["active"] for row in manager.health(deployment)["workers"])
            conflict = command("start", expected=deployment, code=4)
            assert conflict["conflict"]["bundle"] == str(old)
            assert command("stop", expected=deployment)["status"] == "stopped"
            assert command("stop", expected=deployment)["status"] == "already_stopped"
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 8765))
        finally:
            if win32event.WaitForSingleObject(handle, 0) == win32event.WAIT_TIMEOUT:
                win32process.TerminateProcess(handle, 1)
            handle.Close()
    finally:
        desktop.CloseDesktop()
