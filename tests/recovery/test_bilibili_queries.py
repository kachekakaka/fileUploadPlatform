import json
import multiprocessing
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select

from conftest import live_api, save_manifest
from upload_platform.api.app import create_app
from upload_platform.application.accounts import Accounts, MaintenanceRequest
from upload_platform.application.contracts import Empty, ResolutionRequest, Submission
from upload_platform.application.remote_queries import RemoteQueries
from upload_platform.application.service import Service
from upload_platform.domain.core import Problem, uid
from upload_platform.execution.runtime import Supervisor, Worker
from upload_platform.infrastructure import database as db
from upload_platform.infrastructure.files import read_manifest
from test_bilibili_runtime import setup_bilibili as setup_bilibili
from test_process_crashes import wait_until

import pytest


def crash_after_query_exit(config, task_id, key):
    def crash(point):
        if point == "query_exit_confirmed":
            os._exit(91)

    RemoteQueries(Service(db.Database(config), fault=crash)).query(task_id, key)


@pytest.mark.parametrize(
    "first, evidence",
    [
        ("api", "valid"),
        ("worker", "valid"),
        ("worker", "missing"),
        ("api", "invalid"),
        ("api", "newer"),
    ],
)
def test_restart_finishes_exited_query_and_runs_next_upload(setup_bilibili, first, evidence):
    database, service, store, task_id, control = setup_bilibili
    Supervisor(store).execute(store.claim())
    task = service.task(task_id)
    successor = service.submit(task["work_id"], uid(), Submission(), previous=task_id)[1]["tasks"][
        0
    ]["task_id"]
    control.write_text(json.dumps({"review_state": -4}))
    key = uid()
    coordinator = multiprocessing.get_context("spawn").Process(
        target=crash_after_query_exit, args=(database.config, task_id, key)
    )
    coordinator.start()
    try:
        coordinator.join(timeout=25)
        assert coordinator.exitcode == 91
    finally:
        if coordinator.is_alive():
            coordinator.terminate()
            coordinator.join(timeout=5)
        coordinator.close()
    with database.read() as conn:
        (operation,) = db.many(conn, select(db.remote_queries))
    assert operation["status"] == "RUNNING" and operation["execution"]["exit_confirmed"] is True
    path = Path(operation["execution"]["result_path"])
    assert json.loads(path.read_bytes())["evidence"]["review_status"] == -4
    queries = RemoteQueries(service)
    if evidence == "newer":
        control.write_text(json.dumps({"review_state": 0}))
        assert queries.query(task_id, uid())[1]["generation"] == 2
    elif evidence == "missing":
        path.rename(path.with_suffix(".removed"))
    elif evidence == "invalid":
        path.write_text("[]", encoding="utf-8")

    accounts = Accounts(service)
    accounts.startup_validate()
    accounts.run_automatic_once()
    with database.read() as conn:
        (maintenance,) = db.many(conn, select(db.account_maintenance))
        assert maintenance["status"] == "WAITING"
    assert store.claim() is None

    def api_startup():
        # The original engine need not be installed to finish a proven exit on disk.
        with TestClient(
            create_app(replace(database.config, bilibili=None)), base_url=database.config.api_url
        ) as api:
            assert api.get("/api/v1/system/health").status_code == 200
            with database.read() as conn:
                assert db.get(conn, db.remote_queries, operation["id"])["status"] == "FINISHED"

    if first == "api":
        api_startup()
    worker_db = db.Database(database.config)
    stop = threading.Event()
    with ThreadPoolExecutor() as pool:
        worker = pool.submit(Worker(worker_db, stop=stop).run)
        try:
            wait_until(lambda: service.task(successor)["status"] == "SUCCEEDED")
        finally:
            stop.set()
            worker.result(timeout=15)
            worker_db.close()
    if first == "worker":
        api_startup()
    with database.read() as conn:
        closed = db.get(conn, db.remote_queries, operation["id"])
        receipt = db.one(conn, select(db.receipts).where(db.receipts.c.task_id == task_id))
        assert db.get(conn, db.account_maintenance, maintenance["id"])["status"] == "SUCCEEDED"
        assert db.many(conn, select(db.account_blocks)) == []
    if evidence in ("missing", "invalid"):
        assert closed["error"] == receipt["query_error"] == "query_invalid_or_unavailable"
        assert (
            closed["result"] is None
            and receipt["review_status"] == task["receipt"]["review_status"]
        )
    else:
        assert closed["result"]["review_status"] == -4
        assert receipt["review_status"] == (0 if evidence == "newer" else -4)
    assert receipt["query_generation"] == (2 if evidence == "newer" else 1)
    assert closed["status"] == "FINISHED"
    # Only now replay the original key. Neither another startup nor replay may apply it twice.
    queries.recover_exited()
    assert queries.query(task_id, key)[1] == closed
    with database.read() as conn:
        assert db.get(conn, db.receipts, receipt["id"]) == receipt
        assert len(db.many(conn, select(db.remote_queries))) == receipt["query_generation"]


def test_review_failure_preserves_previous_reliable_status_and_query_replay(setup_bilibili):
    from upload_platform.infrastructure.engine_isolation import EngineIsolation

    database, service, store, task_id, control = setup_bilibili
    Supervisor(store).execute(store.claim())
    queries = RemoteQueries(service)
    control.write_text(json.dumps({"review_state": -4}))
    key = uid()
    first = queries.query(task_id, key)[1]
    assert first["result"]["review_status"] == -4
    engine = database.config.bilibili
    isolation = EngineIsolation(
        uid(), {"bilibili": engine.build_id}, lambda _: engine.capabilities()
    )
    database.config = replace(database.config, isolation=isolation)
    isolation.busy(engine.build_id, 32)
    assert queries.query(task_id, key)[1] == first
    with pytest.raises(Problem) as failure:
        queries.query(task_id, uid())
    assert failure.value.code == "engine_unavailable"
    isolation.probe("bilibili", startup=True)
    control.write_text(json.dumps({"query_failure": True}))
    failed = queries.query(task_id, uid())[1]
    assert failed["error"] == "query_inconclusive"
    with database.read() as conn:
        receipt = db.one(conn, select(db.receipts).where(db.receipts.c.task_id == task_id))
        assert receipt["review_status"] == -4
        assert (
            receipt["last_query_at"] is not None and receipt["query_error"] == "query_inconclusive"
        )
        assert len(db.many(conn, select(db.remote_queries))) == 2
    assert service.task(task_id)["status"] == "SUCCEEDED"


@pytest.mark.parametrize("manual", [False, True])
def test_concurrent_query_finalizers_respect_task_version_and_collection(
    setup_bilibili, monkeypatch, manual
):
    database, service, store, draft, control = setup_bilibili
    original = service.task(draft)
    service.cancel(draft, uid(), Empty())
    capabilities = database.config.bilibili.capabilities_file
    data = json.loads(capabilities.read_bytes())
    data["collection_modes"] = {"multipart": ["public"]}
    capabilities.write_text(json.dumps(data))
    root = Path(original["snapshot"]["directory"])
    manifest = read_manifest(root)
    manifest["work"]["collection_name"] = "本机核验"
    save_manifest(root, manifest)
    task_id = service.submit(original["work_id"], uid(), Submission(), previous=draft)[1]["tasks"][
        0
    ]["task_id"]
    control.write_text(
        json.dumps({"outcome": "uncertain", "submit_intent": True, "query_failure": True})
    )
    Supervisor(store).execute(store.claim())
    uncertain = service.task(task_id)
    assert uncertain["status"] == "UNCERTAIN"
    control.write_text("{}")

    def interrupt(point):
        if point == "query_exit_confirmed":
            raise InterruptedError

    queries = RemoteQueries(Service(database, fault=interrupt))
    key = uid()
    with pytest.raises(InterruptedError):
        queries.query(task_id, key)
    if manual:
        service.resolve(
            task_id,
            uid(),
            ResolutionRequest(
                conclusion="succeeded",
                reason="已经人工核对",
                evidence_refs=["fixture-record"],
                expected_task_version=uncertain["version"],
            ),
        )
    barrier = threading.Barrier(2)
    read_result = RemoteQueries._read_result

    def simultaneous_read(operation):
        result = read_result(operation)
        barrier.wait(timeout=10)
        return result

    monkeypatch.setattr(RemoteQueries, "_read_result", staticmethod(simultaneous_read))
    with ThreadPoolExecutor() as pool:
        futures = [pool.submit(RemoteQueries(service).recover_exited) for _ in range(2)]
        for future in futures:
            future.result(timeout=15)
    closed = queries.query(task_id, key)[1]
    assert closed["status"] == "FINISHED" and closed["result"]["aid"] == 123
    with database.read() as conn:
        (receipt,) = db.many(conn, select(db.receipts).where(db.receipts.c.task_id == task_id))
        (collection,) = db.many(
            conn, select(db.collection_jobs).where(db.collection_jobs.c.task_id == task_id)
        )
    assert receipt["source"] == ("manual" if manual else "bilibili-query")
    assert receipt["query_generation"] == (0 if manual else closed["generation"])
    assert collection["state"] == ("needs_id" if manual else "pending")
    assert collection["aid"] == (None if manual else 123)
    assert service.task(task_id)["version"] == uncertain["version"] + 1


def test_query_is_excluded_by_account_maintenance(setup_bilibili):
    _, service, store, task_id, _ = setup_bilibili
    Supervisor(store).execute(store.claim())
    Accounts(service).create(
        uid(), MaintenanceRequest(account_id=service.task(task_id)["account_id"])
    )
    with pytest.raises(Problem) as error:
        RemoteQueries(service).query(task_id, uid())
    assert error.value.code == "maintenance_active"


@pytest.mark.parametrize("conclusion", ["failed", "succeeded"])
def test_rest_manual_resolution_requires_nonblank_references(setup_bilibili, conclusion):
    database, service, store, task_id, control = setup_bilibili
    control.write_text(json.dumps({"crash": True}))
    attempt = store.claim()
    Supervisor(store).execute(attempt)
    task = service.task(task_id)
    assert task["status"] == "UNCERTAIN"
    with database.read() as conn:
        assert db.get(conn, db.attempts, attempt["id"])["exit_confirmed"]
    with (
        live_api(service) as origin,
        httpx.Client(
            base_url=f"{origin}/api/v1/tasks/{task_id}/",
            trust_env=False,
            headers={"X-Upload-Platform-Client": "cli-v1"},
        ) as api,
    ):

        def post(action, body, key=None):
            return api.post(action, json=body, headers={"Idempotency-Key": key or uid()})

        body = dict(
            conclusion=conclusion,
            reason="已人工核验创作中心",
            evidence_refs=["   "],
            expected_task_version=task["version"],
        )
        blank = post("resolve", body)
        assert (blank.status_code, blank.json()["code"]) == (409, "insufficient_evidence")
        assert post("resubmit", {}).status_code == 409
        assert service.task(task_id)["version"] == task["version"]
        assert service.task(task_id)["status"] == "UNCERTAIN"
        with database.read() as conn:
            assert not db.many(conn, select(db.resolutions))
            assert not db.many(conn, select(db.receipts))

        reference = "manual-review:fixture"
        body["evidence_refs"] = [" \t", "  " + reference + "  ", ""]
        key = uid()
        accepted = post("resolve", body, key)
        assert (accepted.status_code, accepted.json()["status"]) == (200, conclusion.upper())
        assert post("resolve", body, key).json() == accepted.json()
        with database.read() as conn:
            (row,) = db.many(conn, select(db.resolutions))
            assert row["evidence_refs"] == [reference] and row["source"] == "manual-bilibili"
            assert row["attempt_id"] == attempt["id"]
            assert db.get(conn, db.attempts, attempt["id"])["status"] == "UNCERTAIN"
            receipts = db.many(conn, select(db.receipts))
            assert [r["evidence"] for r in receipts] == (
                [[reference]] if conclusion == "succeeded" else []
            )
        if conclusion == "failed":
            assert store.claim() is None
            key = uid()
            replacement = post("resubmit", {}, key)
            assert replacement.status_code == 201, replacement.text
            assert post("resubmit", {}, key).json() == replacement.json()
            with database.read() as conn:
                (child,) = db.many(
                    conn, select(db.tasks).where(db.tasks.c.previous_task_id == task_id)
                )
                assert child["id"] == replacement.json()["tasks"][0]["task_id"]


def test_rejected_query_and_automatic_check_release_maintenance(setup_bilibili, tmp_path):
    database, service, store, task_id, _ = setup_bilibili
    Supervisor(store).execute(store.claim())
    original = database.config
    invalid = tmp_path / "invalid.exe"
    invalid.write_bytes(b"not an image")
    database.config = replace(original, bilibili=replace(original.bilibili, executable=invalid))
    accounts = Accounts(service)
    queries = RemoteQueries(service)
    key = uid()
    with pytest.raises(Problem) as rejected:
        queries.query(task_id, key)
    assert rejected.value.code == "query_launch_failed"
    query = queries.query(task_id, key)[1]
    assert query["status"] == "FINISHED" and query["error"].startswith("query_launch_failed:")
    accounts.startup_validate()
    accounts.run_automatic_once()
    with database.read() as conn:
        row = db.one(conn, select(db.account_maintenance))
        assert row["status"] == "FAILED" and row["error"].startswith("maintenance_launch:")
    database.config = original
    with database.read() as conn:
        assert accounts.waiting_reason(conn, row["account_id"]) is None
    operation = accounts.create(uid(), MaintenanceRequest(account_id=row["account_id"]))[1]
    assert operation["status"] == "WAITING"


def test_invalid_credential_schedules_one_noninteractive_renewal(setup_bilibili):
    database, service, store, task_id, control = setup_bilibili
    control.write_text(json.dumps({"outcome": "retryable", "error_code": "CREDENTIAL_INVALID"}))
    Supervisor(store).execute(store.claim())
    with database.read() as conn:
        operations = db.many(conn, select(db.account_maintenance))
        assert len(operations) == 1 and operations[0]["kind"] == "renew"
    assert store.claim() is None
    control.write_text("{}")
    Accounts(service).run_automatic_once()
    with database.read() as conn:
        assert db.get(conn, db.account_maintenance, operations[0]["id"])["status"] == "SUCCEEDED"
        assert db.many(conn, select(db.account_blocks)) == []


def test_late_query_cannot_replace_newer_review_generation(setup_bilibili, tmp_path):
    database, service, store, task_id, control = setup_bilibili
    Supervisor(store).execute(store.claim())
    gate = tmp_path / "old-query-release"
    control.write_text(json.dumps({"query_gate": str(gate), "review_state": -4}))
    with ThreadPoolExecutor() as pool:
        old = pool.submit(RemoteQueries(service).query, task_id, uid())
        try:
            deadline = time.monotonic() + 10
            ready = False
            while time.monotonic() < deadline:
                with database.read() as conn:
                    operation = db.one(conn, select(db.remote_queries))
                if (
                    operation
                    and Path(operation["execution"]["result_path"])
                    .with_name("query-started")
                    .exists()
                ):
                    ready = True
                    break
                time.sleep(0.01)
            assert ready
            RemoteQueries(service).recover_exited()
            with database.read() as conn:
                assert db.get(conn, db.remote_queries, operation["id"])["status"] == "RUNNING"
            control.write_text(json.dumps({"review_state": 0}))
            newer = RemoteQueries(service).query(task_id, uid())[1]
            assert newer["generation"] == 2
            accounts = Accounts(service)
            accounts.startup_validate()
            accounts.run_automatic_once()
            with database.read() as conn:
                (maintenance,) = db.many(conn, select(db.account_maintenance))
                assert maintenance["status"] == "WAITING"
        finally:
            gate.touch()
        assert old.result(timeout=15)[1]["result"]["review_status"] == -4
    with database.read() as conn:
        receipt = db.one(conn, select(db.receipts).where(db.receipts.c.task_id == task_id))
        assert receipt["query_generation"] == 2 and receipt["review_status"] == 0
