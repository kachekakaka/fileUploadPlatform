from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from functools import partial
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import time
from uuid import uuid4

import httpx
import pytest

from helpers.browser_e2e import launch_chrome
from helpers.windows_package import extract_bundle, verify_portable_readme, wait_until
from upload_platform.application.submissions import version
from upload_platform.portable import ADDRESS, Portable, existing_deployment

SCHEMA_V1_SQL = Path(__file__).resolve().parents[1] / "fixtures" / "schema-v1.sql"

pytestmark = pytest.mark.skipif(
    os.name != "nt" or not os.getenv("UPLOAD_PLATFORM_TEST_PORTABLE_ZIP"),
    reason="requires the final portable Windows ZIP",
)


def test_unparsed_arguments_leave_all_profiles_untouched(tmp_path):
    bundle = extract_bundle(os.environ["UPLOAD_PLATFORM_TEST_PORTABLE_ZIP"], tmp_path / "包")
    command = [str(bundle / "runtime/python.exe"), "-B", "-m", "upload_platform.portable_control"]
    local = tmp_path / "用户设置"
    local.mkdir()
    profiles = local / "fileUploadPlatform"
    data = tmp_path / "数据"
    stop = ["stop", "--bundle", str(bundle), "--data-dir", str(data)]
    invalid = [
        ["--help"],
        ["stop", "--bundle", str(bundle)],
        [*stop, "--unknown"],
        [*stop, "--profile", "dev-a", "--unknown"],
        [*stop, "--profile=../escape"],
    ]

    def snapshot():
        return {p: p.read_bytes() if p.is_file() else None for p in local.rglob("*")}

    for existing in (False, True):
        if existing:
            for name in ("MuMu", "dev-a"):
                home = profiles / name
                home.mkdir(parents=True)
                (home / "control.log").write_bytes(b'{"previous":true}\r\n')
        before = snapshot()
        for args in invalid:
            result = subprocess.run(
                command + args,
                env={**os.environ, "LOCALAPPDATA": str(local)},
                capture_output=True,
                timeout=30,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            assert result.returncode == 2 and not result.stderr, result
            assert len(result.stdout.splitlines()) == 1
            payload = json.loads(result.stdout)
            assert payload["ok"] is False and payload["code"] == "invalid_arguments"
            assert payload["control_log"] is None
            assert snapshot() == before and not data.exists()


@pytest.fixture
def portable_case(tmp_path, monkeypatch):
    with socket.socket() as probe:
        try:
            probe.bind(("127.0.0.1", 8765))
        except OSError:
            pytest.skip("existing service owns port 8765")
    bundle = extract_bundle(os.environ["UPLOAD_PLATFORM_TEST_PORTABLE_ZIP"], tmp_path / "新 包")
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

    playwright = pytest.importorskip("playwright.sync_api")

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

        with launch_chrome(playwright) as browser:
            page = browser.new_page()
            page.goto(ADDRESS + "/embed/app/overview?deployment=" + deployment)
            page.get_by_role("heading", name="概览").wait_for()
            original = submit(6)
            wait_until(lambda: status(original) == "RUNNING")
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
    # 模拟 MuMu 默认工作区目录布局。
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
        conn.executescript(SCHEMA_V1_SQL.read_text(encoding="utf-8"))
        conn.execute("INSERT INTO schema_version(id, version) VALUES ('core', 1)")
        conn.execute("INSERT INTO source_roots(id, directory) VALUES ('r1', 'D:/legacy-work')")
        conn.execute(
            "INSERT INTO upload_works(id, root_id, manifest, created_at, updated_at) "
            "VALUES ('legacy-work-1', 'r1', '{}', 1.0, 1.0)"
        )
    original_db = database.read_bytes()
    assert command("start", code=1)["code"] == "portable_database"
    assert database.read_bytes() == original_db
    assert not Path(str(database) + "-wal").exists() and not Path(str(database) + "-shm").exists()
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as conn:
        assert conn.execute("SELECT id FROM upload_works").fetchall() == [("legacy-work-1",)]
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


def test_portable_release_matches_runtime_and_readme(tmp_path):
    bundle = extract_bundle(os.environ["UPLOAD_PLATFORM_TEST_PORTABLE_ZIP"], tmp_path / "清单校验")
    manifest = json.loads((bundle / "release.json").read_text(encoding="utf-8"))
    engine_count = (
        int(manifest.get("engine_build_id") is not None)
        + int(manifest.get("baidu_engine_build_id") is not None)
        + int(manifest.get("gdrive_engine_build_id") is not None)
    )
    assert engine_count >= 1
    declared = manifest.get("control_start_timeout_sec")
    assert type(declared) is int and declared > 0, manifest
    expected, schema = subprocess.check_output(
        [
            str(bundle / "runtime/python.exe"),
            "-B",
            "-c",
            "from upload_platform.portable import control_start_timeout_sec\n"
            "from upload_platform.infrastructure.database import SCHEMA_VERSION\n"
            f"print(control_start_timeout_sec({engine_count}), SCHEMA_VERSION)",
        ],
        text=True,
        timeout=30,
        creationflags=subprocess.CREATE_NO_WINDOW,
    ).split()
    assert declared == int(expected)
    if engine_count == 2:
        assert declared == 180
    elif engine_count == 3:
        assert declared == 210
    info = Portable(bundle, tmp_path / "home").bundle_declarations()
    assert info["control_start_timeout_sec"] == declared
    verify_portable_readme(bundle / "README.md", int(schema))
