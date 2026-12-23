import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
import shutil
import socket
import subprocess
import sys
from threading import Event

import httpx
import pytest
from sqlalchemy import select, update

from conftest import save_manifest
from upload_platform.application.contracts import Empty, Submission
from upload_platform.domain.core import now, uid
from upload_platform.execution.leases import ExecutionStore
from upload_platform.execution.runtime import Supervisor, Worker
from upload_platform.infrastructure import database as db
from upload_platform.infrastructure.windows import stop_verified
from upload_platform.infrastructure.files import read_manifest
from test_bilibili_runtime import setup_bilibili as setup_bilibili
from helpers.engine_isolation import lock_engine_image
from test_process_crashes import env_for, wait_until, write_runtime_config


def engine_runtime_config(config, tmp_path, *, api_url=None) -> tuple[Path, dict]:
    deployment = config.bilibili
    config_file = tmp_path / "deployment.json"
    config_file.write_text(
        json.dumps(
            {
                "executable": str(deployment.executable),
                "build_id": deployment.build_id,
                "state_root": str(deployment.state_root),
                "capabilities_file": str(deployment.capabilities_file),
                "allow_test_engine": True,
                "test_arguments": list(deployment.test_arguments),
            }
        )
    )
    runtime_cfg = write_runtime_config(
        config,
        tmp_path / "runtime-config.json",
        api_url=api_url,
        bilibili_config=config_file,
    )
    return runtime_cfg, env_for(config)


@pytest.mark.parametrize("failure", ["locked", "missing", "after_create"])
def test_engine_start_requires_proof_of_noncreation(setup_bilibili, tmp_path, failure):
    database, service, _, task_id, _ = setup_bilibili
    config = database.config
    image = tmp_path / "engine.exe"
    if failure != "after_create":
        shutil.copyfile(config.bilibili.executable, image)
        config = replace(config, bilibili=replace(config.bilibili, executable=image))

    def interrupt(point):
        if failure == "missing" and point == "after_intent":
            image.rename(tmp_path / "withdrawn.exe")
        if point == "after_create":
            raise OSError("failed after CreateProcessW, before identity was saved")

    worker_db = db.Database(config)
    try:
        store = ExecutionStore(worker_db)
        store.register()
        attempt = store.claim()
        with lock_engine_image(image) if failure == "locked" else nullcontext():
            Supervisor(store, interrupt).execute(attempt)
        if failure == "after_create":
            takeover = ExecutionStore(database, clock=lambda: now() + config.lease_seconds + 1)
            takeover.register()
            Supervisor(takeover).recover(takeover.recovery_claim())
    finally:
        worker_db.close()

    task = service.task(task_id)
    saved = task["attempt"]
    assert saved["handed_off_at"] is None and "pid" not in saved["execution"]
    with database.read() as conn:
        leases = db.many(conn, select(db.leases).where(db.leases.c.attempt_id == saved["id"]))
    assert len(leases) == 2
    if failure == "after_create":
        assert task["status"] == "RECOVERY_PENDING"
        assert saved["error"] == "launch_window_unconfirmed" and not saved["exit_confirmed"]
        assert all(row["released_at"] is None for row in leases)
    elif failure == "locked":
        assert task["status"] == "RETRY_WAIT" and saved["exit_confirmed"]
        assert saved["status"] == "RETRYABLE_FAILURE"
        assert saved["error"] == "engine_unavailable"
        assert saved["execution"]["exit_proof"] == "create_process_rejected"
        assert all(row["released_at"] is not None for row in leases)
    else:
        assert task["status"] == "FAILED" and saved["exit_confirmed"]
        assert saved["error"] == "invalid_engine_command"
        assert all(row["released_at"] is not None for row in leases)


@pytest.mark.parametrize(
    "contents,cancel",
    [
        (b"Fixture for a damaged executable", False),
        (b"", False),
        (b"Fixture for a damaged executable", True),
    ],
    ids=["original-image", "empty-image", "cancelled"],
)
def test_windows_rejects_invalid_engine_before_handoff(setup_bilibili, tmp_path, contents, cancel):
    database, service, _, task_id, _ = setup_bilibili
    original = service.task(task_id)
    assert original["retry_policy"]["max_attempts"] >= 2
    with database.transaction() as conn:
        conn.execute(
            update(db.accounts)
            .where(db.accounts.c.id == original["account_id"])
            .values(concurrency_limit=1)
        )
    image = tmp_path / "invalid.exe"
    image.write_bytes(contents)
    with pytest.raises(OSError) as rejected_image:
        subprocess.run([str(image)], check=True, creationflags=subprocess.CREATE_NO_WINDOW)
    assert rejected_image.value.winerror in (193, 216)
    broken = db.Database(
        replace(database.config, bilibili=replace(database.config.bilibili, executable=image))
    )
    try:
        store = ExecutionStore(broken)
        store.register()
        attempt = store.claim()

        def cancel_before_create(point):
            if cancel and point == "after_intent":
                service.cancel(task_id, uid(), Empty())

        Supervisor(store, cancel_before_create).execute(attempt)
    finally:
        broken.close()
    rejected = service.task(task_id)
    assert rejected["status"] == ("CANCELLED" if cancel else "FAILED"), rejected
    saved = rejected["attempt"]
    assert saved["status"] == ("CANCELLED" if cancel else "PERMANENT_FAILURE")
    assert saved["error"] == f"engine_invalid_executable_format:{rejected_image.value.winerror}"
    assert saved["exit_confirmed"] and saved["execution"]["exit_proof"] == "create_process_rejected"
    assert "pid" not in saved["execution"] and saved["handed_off_at"] is None
    assert rejected["receipt"] is None
    with database.read() as conn:
        leases = db.many(conn, select(db.leases).where(db.leases.c.attempt_id == saved["id"]))
        assert len(leases) == 2 and len({row["scope"] for row in leases}) == 2
        assert all(row["released_at"] == saved["ended_at"] for row in leases)
    events = service.event_page(task_id)["items"]
    assert any(
        event["payload"].get("exit_proof") == "create_process_rejected"
        and event["payload"].get("error") == saved["error"]
        for event in events
    )
    if cancel:
        return

    # Queue another submission for the same single slot, then restart with the working engine.
    directory = Path(original["snapshot"]["directory"])
    manifest = read_manifest(directory)
    manifest["upload_units"].append({**manifest["upload_units"][0], "id": "other"})
    save_manifest(directory, manifest)
    tasks = service.submit(original["work_id"], uid(), Submission())[1]["tasks"]
    (other,) = [item["task_id"] for item in tasks if item["created"]]
    stop = Event()
    worker_db = db.Database(database.config)
    with ThreadPoolExecutor() as pool:
        worker = pool.submit(Worker(worker_db, stop=stop).run)
        try:
            wait_until(lambda: service.task(other)["status"] == "SUCCEEDED")
        finally:
            stop.set()
            worker.result(timeout=15)
            worker_db.close()
    future = now() + sum(original["retry_policy"]["retry_delays_seconds"]) + 1
    observer = ExecutionStore(database, clock=lambda: future)
    observer.register()
    assert observer.recovery_claim() is None and observer.claim() is None
    assert service.task(task_id)["attempt_count"] == 1

    with socket.socket() as port:
        port.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{port.getsockname()[1]}"
    runtime_cfg, env = engine_runtime_config(database.config, tmp_path, api_url=url)
    command = [sys.executable, "-m", "upload_platform", "--config", str(runtime_cfg)]
    with (tmp_path / "reupload-api.log").open("w", encoding="utf-8") as log:
        server = subprocess.Popen(
            command + ["server"],
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        try:
            with httpx.Client(base_url=url, trust_env=False) as client:

                def healthy():
                    try:
                        return client.get("/api/v1/system/health").is_success
                    except httpx.ConnectError:
                        return False

                wait_until(healthy)
            result = subprocess.run(
                command + ["--json", "task", "reupload", task_id],
                env=env,
                capture_output=True,
                encoding="utf-8",
                timeout=25,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            assert result.returncode == 0, result.stderr
            (child,) = json.loads(result.stdout)["operation_result"]["tasks"]
            assert child["created"] and child["previous_task_id"] == task_id
            assert service.task(child["task_id"])["status"] == "QUEUED"
            assert service.task(task_id)["attempt"] == saved
        finally:
            server.terminate()
            server.wait(timeout=10)


@pytest.mark.parametrize(
    "point,expected",
    [
        ("after_intent", "RECOVERY_PENDING"),
        ("after_identity", "RETRY_WAIT"),
        ("after_handoff", "UNCERTAIN"),
        ("during_bilibili_send", "UNCERTAIN"),
        ("after_bilibili_send", "UNCERTAIN"),
        ("after_result_before_commit", "SUCCEEDED"),
    ],
)
def test_actual_worker_death_at_bilibili_boundaries(setup_bilibili, tmp_path, point, expected):
    import win32job

    database, service, _, task_id, control = setup_bilibili
    marker, gate = tmp_path / "crash.json", tmp_path / "release-crash"
    if point in ("during_bilibili_send", "after_bilibili_send"):
        control.write_text(json.dumps({"gate": str(tmp_path / "hold-engine-before-submit")}))
    helper = Path(__file__).parents[1] / "helpers/worker_once.py"
    runtime_cfg, base_env = engine_runtime_config(database.config, tmp_path)
    environment = {
        **base_env,
        "UPLOAD_PLATFORM_TEST_CRASH_GATE": str(gate),
        "BUE_FIXTURE_CONTROL": str(control),
    }
    job = None
    with (tmp_path / "worker.log").open("w", encoding="utf-8") as log:
        process = subprocess.Popen(
            [sys.executable, str(helper), str(runtime_cfg), point, str(marker)],
            env=environment,
            stdout=log,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        try:
            wait_until(marker.exists)
            evidence = json.loads(marker.read_text())
            with database.read() as conn:
                attempt = db.get(conn, db.attempts, evidence["attempt_id"])
            if attempt["execution"].get("assigned"):
                job = win32job.OpenJobObject(
                    0x0004 | 0x0008, False, attempt["execution"]["job_name"]
                )
            if point in ("during_bilibili_send", "after_bilibili_send"):
                received = Path(attempt["execution"]["result_path"]).with_name(
                    "fixture-received.json"
                )
                if point == "after_bilibili_send":
                    wait_until(received.is_file)
                    assert json.loads(received.read_text())["identity"]["task_id"] == task_id
                else:
                    assert not received.exists()
            gate.touch()
            assert process.wait(timeout=10) == 91
            store = ExecutionStore(database)
            store.register()
            wait_until(
                lambda: (
                    now()
                    > service.task(task_id)["attempt"]["heartbeat_at"]
                    + database.config.lease_seconds
                    + 0.1
                )
            )
            Supervisor(store).recover(store.recovery_claim())
            task = service.task(task_id)
            assert task["status"] == expected, task
            if point in ("during_bilibili_send", "after_bilibili_send"):
                assert task["attempt_count"] == 1 and task["receipt"] is None
                assert store.claim() is None
            with database.read() as conn:
                leases = db.many(conn, select(db.leases).where(db.leases.c.released_at.is_(None)))
                receipts = db.many(conn, select(db.receipts))
            assert bool(leases) == (expected == "RECOVERY_PENDING")
            if expected == "RECOVERY_PENDING":
                assert len(leases) == 2 and not task["attempt"]["exit_confirmed"]
            assert len(receipts) == (1 if expected == "SUCCEEDED" else 0)
            if expected == "SUCCEEDED":
                assert len(service.event_page(task_id)["items"]) == len(
                    {x["id"] for x in service.event_page(task_id)["items"]}
                )
        finally:
            gate.touch()
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=5)
            task = service.task(task_id)
            if task["attempt"] and task["attempt"]["execution"].get("assigned"):
                stop_verified(task["attempt"]["execution"])
            if job:
                job.Close()
