"""Cross-repository contract test: real Rust, real Core, local HTTP only."""

import importlib.util
import json
import os
from dataclasses import replace
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import queue
import shutil
import subprocess
from threading import Event
import time
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from conftest import save_manifest
from upload_platform.adapters.bilibili.config import EngineConfig
from upload_platform.api.app import create_app
from upload_platform.application.accounts import Accounts, MaintenanceRequest, ProcessIdentity
from upload_platform.application.contracts import (
    Registration,
    RetryPolicy,
    ScheduleRequest,
    Submission,
)
from upload_platform.application.remote_queries import RemoteQueries
from upload_platform.application.service import Service
from upload_platform.domain.core import uid, utc
from upload_platform.execution.leases import ExecutionStore
from upload_platform.execution.runtime import Supervisor
from upload_platform.infrastructure.database import Database
from upload_platform.infrastructure.windows import JobHost
from upload_platform.scheduling.runtime import ScheduleService, Scheduler


pytestmark = pytest.mark.skipif(
    not os.getenv("BUE_TEST_EXECUTABLE") or not os.getenv("BUE_HTTP_TEST_MODULE"),
    reason="requires separately built fixture Rust engine and its HTTP fixture module",
)


@pytest.fixture
def real_bilibili(config, tmp_path, monkeypatch):
    executable = Path(os.environ["BUE_TEST_EXECUTABLE"])
    capabilities = json.loads(subprocess.check_output([str(executable), "capabilities"], text=True))
    assert capabilities["engine_build_id"].endswith("-fixture")
    capability_file = tmp_path / "capabilities.json"
    capability_file.write_text(json.dumps({**capabilities, "verified_hide_in_space": True}))
    spec = importlib.util.spec_from_file_location(
        "bue_http_fixture", os.environ["BUE_HTTP_TEST_MODULE"]
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    fixture = module.server.__wrapped__()
    server = next(fixture)
    monkeypatch.setenv("BUE_PROTOCOL_FIXTURE", server[0])
    database = Database(
        replace(
            config,
            bilibili=EngineConfig(
                executable,
                capabilities["engine_build_id"],
                tmp_path / "private",
                capability_file,
                True,
            ),
        )
    )
    service = Service(database)
    accounts = Accounts(service)
    try:
        database.initialize()
        operation = accounts.create(uid(), MaintenanceRequest())[1]
        started = accounts.start(operation["id"], uid())[1]

        def persist(value):
            accounts.process(
                operation["id"],
                uid(),
                ProcessIdentity(**{k: value[k] for k in ("pid", "creation_time", "assigned")}),
            )

        host = JobHost(started["execution"], persist, command=started["command"])
        try:
            host.send(started["engine_request"])
            deadline = time.monotonic() + 20
            while (not host.exited() or host.active_count()) and time.monotonic() < deadline:
                try:
                    line = host.messages.get(timeout=0.05)
                except queue.Empty:
                    continue
                if line and json.loads(line).get("type") == "account_identified":
                    identity = accounts.identified(operation["id"], uid())[1]
                    assert identity["ready"]
                    host.send(
                        {
                            "type": "maintenance_ready",
                            "operation_id": operation["id"],
                            "verified_mid": identity["verified_mid"],
                        }
                    )
            assert host.exited() and host.active_count() == 0
            assert accounts.complete(operation["id"], uid())[1]["status"] == "SUCCEEDED"
        finally:
            if not host.exited() or host.active_count():
                host.stop()
            host.close()
        yield service, server
    finally:
        database.close()
        fixture.close()


@pytest.fixture
def bilibili_work(work_factory):
    def create(*, single=False, parent=None, **options):
        directory, manifest = work_factory(directory=parent / uid() if parent else None)
        manifest["work"].pop("cover", None)
        if single:
            manifest["upload_units"][0].update(mode="independent", videos=["v1"])
        for video in manifest["assets"]["videos"]:
            video.pop("subtitles", None)
        manifest["upload_units"][0]["targets"] = [
            {
                "platform": "bilibili",
                "account": "bilibili:42",
                "options": {
                    "category_id": 171,
                    "copyright": 1,
                    "publish_mode": "public",
                    **options,
                },
            }
        ]
        save_manifest(directory, manifest)
        return directory, manifest

    return create


@pytest.mark.skipif(not os.getenv("BAIDU_FIXTURE_ENGINE_EXE"), reason="requires both engines")
def test_paused_baidu_backlog_allows_one_mixed_receipt_and_bilibili_execution(
    real_bilibili, bilibili_work, tmp_path, clock
):
    from sqlalchemy import select
    from helpers.claim_queue import count_claim_reads, queue_settlements
    from helpers.engine_isolation import isolate, lock_engine_image
    from test_baidu_real_engine_p2 import _make_baidu_config
    from upload_platform.infrastructure import database as db

    service, (_, remote, _) = real_bilibili
    service.clock = clock
    database = service.database
    baidu = _make_baidu_config(
        tmp_path, Path(os.environ["BAIDU_FIXTURE_ENGINE_EXE"]), "http://127.0.0.1:1"
    ).baidu
    database.config = replace(database.config, baidu=baidu)
    isolation, image = isolate(database, tmp_path, "baidu")
    account = uid()
    with database.transaction() as conn:
        conn.execute(
            db.accounts.insert().values(
                id=account,
                reference="baidu:123",
                remote_user_id="123",
                credential_reference="123-v1.json",
                platform="baidu",
                display_name="test",
                concurrency_limit=1,
            )
        )
    root, manifest = bilibili_work()
    manifest["version"] = 2
    names = [f"f{i}" for i in range(132)]
    for name in names:
        (root / name).write_bytes(b"x")
        (root / ("d" + name)).mkdir()
    manifest["assets"]["files"] = [dict(id=name, path=name) for name in names]
    manifest["upload_units"].insert(
        0,
        dict(
            id="backup",
            mode="file_set",
            files=[dict(asset=name, relative_path=name) for name in names],
            directories=[dict(id="d" + name, relative_path="d" + name) for name in names],
            targets=[
                dict(
                    platform="baidu",
                    account=account,
                    options=dict(remote_directory="/", conflict_policy="fail"),
                )
            ],
        ),
    )
    work = manifest["work"]["id"]
    key = uid()
    body = Submission(directory=str(root), manifest=manifest)
    store = ExecutionStore(database, clock=clock)
    store.register()
    with lock_engine_image(image):
        isolation.busy(baidu.build_id, 32)
        service.registration(uid(), Registration(directory=str(root), manifest=manifest))
        receipt = service.submit(work, key, body)[1]
        assert len(receipt["tasks"]) == 133 and len(receipt["directory_operations"]) == 132
        assert service.submit(work, key, body)[1] == receipt
        waiting = {}
        with database.transaction() as conn:
            for table in (db.tasks, db.directory_operations):
                ids = list(conn.scalars(select(table.c.id).where(table.c.account_id == account)))
                waiting[table] = ids
                queue_settlements(conn, table, clock(), *ids[-3:])
                conn.execute(
                    table.update()
                    .where(table.c.account_id != account)
                    .values(next_attempt_at=clock() + 1)
                )
        clock.value += 1
        assert store.claim_directory() is None
        with count_claim_reads(database, db.tasks) as counts:
            attempt = store.claim()
        assert counts["candidate_pages"] == 1 and attempt["task_id"] not in waiting[db.tasks]
        Supervisor(store).execute(attempt)
        assert service.task(attempt["task_id"])["status"] == "SUCCEEDED"
        assert len(remote["submissions"]) == 1
        with database.read() as conn:
            assert not conn.scalar(
                select(db.leases.c.id).where(db.leases.c.scope == "account:" + account)
            )
            for table, ids in waiting.items():
                rows = {
                    r["id"]: r
                    for r in db.many(conn, select(table).where(table.c.account_id == account))
                }
                assert [rows[i]["status"] for i in ids[-3:]] == [
                    "CANCELLED",
                    "EXPIRED",
                    "CANCELLED",
                ]
                assert all(
                    rows[i]["status"] == "QUEUED"
                    and not rows[i]["attempt_count"]
                    and rows[i]["next_attempt_at"] == clock() - 1
                    for i in ids[:-3]
                )
    isolation.probe("baidu", startup=True)
    first = store.claim()
    assert first["task_id"] == min(waiting[db.tasks][:-3])
    assert store.claim_directory() is None
    store.finish(first, "permanent", proof="no_execution_intent")
    assert store.claim_directory()["operation_id"] == min(waiting[db.directory_operations][:-3])


@pytest.fixture
def ordinary_api(real_bilibili):
    service, _ = real_bilibili
    database = service.database
    with TestClient(
        create_app(database.config, database, service),
        base_url=database.config.api_url,
        headers={"X-Upload-Platform-Client": "cli-v1"},
    ) as api:
        yield api


def post(api, path, body, key=None):
    return api.post(f"/api/v1{path}", json=body, headers={"Idempotency-Key": key or uid()})


@pytest.mark.parametrize(
    "scenario",
    [
        "existing",
        "create",
        "duplicate",
        "add_rejected",
        "lost_create",
        "lost_add",
        "incomplete",
        "page_error",
        "foreign",
        "create_limit",
    ],
)
def test_collection_after_acceptance(real_bilibili, bilibili_work, ordinary_api, scenario):
    from sqlalchemy import update
    from upload_platform.execution.collection_worker import CollectionWorker
    from upload_platform.infrastructure import database as db
    from upload_platform.application.submissions import version

    service, (_, remote, _) = real_bilibili
    name = "周末录播"
    directory, manifest = bilibili_work(publish_mode="self_only")
    manifest["work"]["collection_name"] = name
    titles = ["22:15–23:30", "23:30–次日 00:10"]
    for video, title in zip(manifest["assets"]["videos"], titles, strict=True):
        video["metadata"]["title"] = title
    save_manifest(directory, manifest)
    path = directory / "upload.yaml"
    key = uid()
    body = {
        "manifest_path": str(path),
        "asset_root": str(directory),
        "expected_version": version(path.read_bytes()),
    }
    preview = post(
        ordinary_api,
        "/submissions/preview",
        {"manifest_path": str(path), "asset_root": str(directory)},
    ).json()["manifest"]
    assert preview["work"]["collection_name"] == name
    assert [v["metadata"]["title"] for v in preview["assets"]["videos"]] == titles
    assert not any("/creative/web/season" in url for url in remote["calls"])
    accepted = post(ordinary_api, "/submissions", body, key)
    assert accepted.status_code == 201, accepted.text
    (task_id,) = accepted.json()["task_ids"]
    headers = {"Idempotency-Key": key, "Origin": "http://localhost:30999"}
    api = ordinary_api

    def status():
        response = api.get("/api/v1/submissions/status", headers=headers)
        assert response.headers["access-control-allow-origin"] == "*"
        return response.json()["tasks"][0]

    assert status()["collection"]["state"] == "awaiting_upload"
    manifest["work"]["collection_name"] = "修改后的合集"
    manifest["assets"]["videos"][0]["metadata"]["title"] = "修改后的标题"
    save_manifest(directory, manifest)
    store = ExecutionStore(service.database)
    store.register()
    Supervisor(store).execute(store.claim())
    assert status()["aid"] == 123 and status()["collection"]["state"] == "pending"
    assert [v["title"] for v in remote["submissions"][0]["videos"]] == titles
    assert status()["collection"]["name"] == name
    if scenario == "duplicate":
        remote["seasons"] = [(i, name if i in (2, 31) else "其他") for i in range(1, 32)]
        remote["overlap_page"] = True
    elif scenario in ("existing", "add_rejected", "lost_add", "foreign"):
        remote["seasons"] = [(6, name)]
    elif scenario == "page_error":
        remote.update(seasons=[(i, "其他") for i in range(1, 32)], reject_page=True)
    if scenario == "foreign":
        remote["season_mid"] = 43
    remote["incomplete_list"] = scenario == "incomplete"
    remote["drop_add"] = scenario == "lost_add"
    remote["collection_limit"] = scenario == "create_limit"
    remote["reject_add"] = scenario == "add_rejected"
    remote["drop_create"] = scenario == "lost_create"
    worker = CollectionWorker(service.database)
    worker.tick()
    if scenario in ("incomplete", "page_error", "foreign", "create_limit"):
        result = status()["collection"]
        assert result["state"] == "failed" and result["error"] and status()["aid"] == 123
        assert not any("/season/switch" in path for path in remote["calls"])
        if scenario == "create_limit":
            assert "20082" in result["error"] and "创建合集" in result["error"]
        else:
            assert not any("/season/add" in path for path in remote["calls"])
        return
    if scenario == "lost_add":
        assert status()["collection"]["state"] == "uncertain"
        assert post(api, f"/tasks/{task_id}/collection/retry", {}).status_code == 200
        CollectionWorker(service.database).tick()
        assert sum("/season/switch" in path for path in remote["calls"]) == 1
    if scenario == "add_rejected":
        assert status()["collection"]["state"] == "failed", status()
        assert service.work(manifest["work"]["id"])["collection_counts"] == {"failed": 1}
        assert api.get("/api/v1/tasks").json()["items"][0]["collection"]["error"]
        remote["reject_add"] = False
        assert post(api, f"/tasks/{task_id}/collection/retry", {}).status_code == 200
        worker.tick()
    if scenario == "lost_create":
        assert status()["collection"]["state"] == "uncertain", status()

        def due():
            with service.database.transaction() as conn:
                conn.execute(update(db.collection_jobs).values(due=0))

        due()
        CollectionWorker(service.database).tick()
        assert status()["collection"]["state"] == "uncertain"
        remote["hide_seasons"] = False
        due()
        CollectionWorker(service.database).tick()
        assert len(remote["seasons"]) == 1
    result = status()["collection"]
    assert result["state"] == "joined", result
    if scenario == "duplicate":
        assert (
            result["match_count"] == 2 and result["season_id"] == 2 and "第一个" in result["notice"]
        )
    assert remote["members"][result["season_id"] + 100] == [123]
    assert len(remote["submissions"]) == 1
    assert api.get("/api/v1/submissions/result", headers=headers).json() == accepted.json()
    assert service.work(manifest["work"]["id"])["collection_counts"] == {"joined": 1}
    assert (
        api.get("/api/v1/submissions/status", headers={"Idempotency-Key": uid()}).status_code == 404
    )


@pytest.mark.parametrize(
    "single, second_part_failure, hide, mode",
    [
        (True, False, False, "public"),
        (True, False, True, "public"),
        (True, False, False, "self_only"),
        (True, False, True, "self_only"),
        (False, False, False, "public"),
        (False, False, True, "public"),
        (False, False, False, "self_only"),
        (False, False, True, "self_only"),
        (False, True, False, "public"),
    ],
    ids=[
        "single-public",
        "single-hidden",
        "single-private",
        "single-private-hidden",
        "multi-public",
        "multi-hidden",
        "multi-private",
        "multi-private-hidden",
        "p2-complete",
    ],
)
def test_real_core_and_rust_login_upload_query_contract(
    real_bilibili, bilibili_work, monkeypatch, single, second_part_failure, hide, mode
):
    service, server = real_bilibili
    config = service.database.config
    deployment = replace(
        config.bilibili, allow_self_only=mode == "self_only", allow_hide_in_space=hide
    )
    capabilities = deployment.capabilities()
    capabilities.update(verified_publish_modes=["public"], verified_hide_in_space=False)
    deployment.capabilities_file.write_text(json.dumps(capabilities), encoding="utf-8")
    monkeypatch.setattr(service.database, "config", replace(config, bilibili=deployment))

    directory, manifest = bilibili_work(single=single, publish_mode=mode, hide_in_space=hide)
    options = manifest["upload_units"][0]["targets"][0]["options"]
    key = uid()
    registration = service.registration(
        key, Registration(directory=str(directory), manifest=manifest)
    )
    if not hide:
        options.pop("hide_in_space")
        assert (
            service.registration(key, Registration(directory=str(directory), manifest=manifest))
            == registration
        )
    submission = Submission(retry_policy=RetryPolicy(max_attempts=1, retry_delays_seconds=[]))
    task_id = service.submit(manifest["work"]["id"], uid(), submission)[1]["tasks"][0]["task_id"]
    store = ExecutionStore(service.database)
    store.register()
    if second_part_failure:
        server[1]["bucket_fault"] = {
            "path": "/bucket/key2.mp4",
            "step": "complete",
            "remaining": 3,
            "status": 503,
        }
    Supervisor(store).execute(store.claim())
    task = service.task(task_id)
    if second_part_failure:
        assert task["status"] == "FAILED", task
        assert task["attempt_count"] == 1 and task["attempt"]["exit_confirmed"]
        assert task["attempt"]["result"]["error"] == {
            "code": "VIDEO_UPLOAD_FAILED_P2_COMPLETE_HTTP_503"
        }
        assert task["attempt"]["result"]["submission_state"] == "not_submitted"
        assert task["receipt"] is None and server[1]["submissions"] == []
        assert server[2] not in json.dumps(task)
        return
    assert task["status"] == "SUCCEEDED", task
    assert not task["receipt"]["fake"] and task["receipt"]["evidence"]["aid"] == 123
    from upload_platform.execution.collection_worker import CollectionWorker

    CollectionWorker(service.database).tick()
    assert not service.task(task_id).get("collection")
    assert not any("/creative/web/season" in path for path in server[1]["calls"])
    server[1]["review_state"] = -4
    assert RemoteQueries(service).query(task_id, uid())[1]["result"]["review_status"] == -4
    [posted] = server[1]["submissions"]
    assert posted["space_hidden"] == (1 if hide else 2)
    assert posted["is_only_self"] == (1 if mode == "self_only" else 0)
    assert [part["title"] for part in posted["videos"]] == (
        ["第一 P"] if single else ["第一 P", "第二 P"]
    )
    assert task["snapshot"]["target"]["options"]["publish_mode"] == mode
    assert task["snapshot"]["target"]["options"].get("hide_in_space", False) is hide
    assert server[2] not in json.dumps(service.task(task_id))


@pytest.mark.parametrize("single", [True, False], ids=["scheduled-single", "periodic-multi"])
def test_public_release_scope_preserves_scheduled_ledger_and_part_order(
    real_bilibili, ordinary_api, bilibili_work, tmp_path, clock, monkeypatch, single
):
    service, (_, platform, _) = real_bilibili
    deployment = service.database.config.bilibili
    caps = deployment.capabilities()
    assert caps["supports_hide_in_space"] and caps["supports_self_only"]
    caps["verified_publish_modes"] = ["public"]
    caps.pop("verified_hide_in_space")
    deployment.capabilities_file.write_text(json.dumps(caps), encoding="utf-8")
    monkeypatch.setattr(service, "clock", clock)
    parent = tmp_path / "public-works"
    assert not platform["submissions"]

    directory, manifest = bilibili_work(single=single, parent=parent)
    work_id = manifest["work"]["id"]
    assert (
        post(
            ordinary_api, "/works", {"directory": str(directory), "manifest": manifest}
        ).status_code
        == 201
    )
    route = f"/works/{work_id}"
    [preview] = post(ordinary_api, f"{route}/preview", {}).json()["expanded"]
    store = ExecutionStore(service.database, clock=clock)
    store.register()
    if single:
        response = post(
            ordinary_api,
            f"{route}/submit",
            {
                "execution_type": "scheduled",
                "scheduled_at": utc(clock() + 2),
            },
        )
        assert response.status_code == 201
        assert store.claim() is None
    else:
        ScheduleService(service).create(
            uid(),
            ScheduleRequest(
                parent_directory=str(parent),
                kind="daily",
                local_time="00:00:01",
                timezone="UTC",
            ),
        )
    clock.value += 2
    if not single:
        scheduler = Scheduler(service, "public-periodic-test")
        scheduler.tick()
        scheduler.tick()
    [scheduled] = ordinary_api.get("/api/v1/tasks").json()["items"]
    response = post(ordinary_api, f"{route}/submit", {})
    assert response.status_code == 201
    [reused] = response.json()["tasks"]
    assert reused["task_id"] == scheduled["id"] and not reused["created"]
    assert reused["snapshot"]["target"] == preview["target"]
    Supervisor(store).execute(store.claim())
    result = service.task(reused["task_id"])
    assert result["status"] == "SUCCEEDED" and result["receipt"]["evidence"]["query_verified"]
    [posted] = platform["submissions"]
    assert (posted["is_only_self"], posted["space_hidden"]) == (0, 2)
    assert [video["title"] for video in posted["videos"]] == [
        part["title"] for part in preview["parts"]
    ]
    assert store.claim() is None


@pytest.mark.parametrize(
    "fault",
    [
        "drop_response",
        "response_timeout",
        "unwritable_result",
        "multiple_matches",
        "incomplete_pages",
    ],
)
def test_ordinary_posting_response_loss_recovers_without_reposting(
    real_bilibili, ordinary_api, bilibili_work, tmp_path, fault
):
    service, (_, platform, _) = real_bilibili
    directory, manifest = bilibili_work()
    registration = {"directory": str(directory), "manifest": manifest}
    assert post(ordinary_api, "/works", registration).status_code == 201
    route = f"/works/{manifest['work']['id']}"
    preview_response = post(ordinary_api, f"{route}/preview", {})
    assert preview_response.status_code == 200
    [preview] = preview_response.json()["expanded"]
    assert preview["target"]["options"]["publish_mode"] == "public"

    request = {"retry_policy": {"max_attempts": 3, "retry_delays_seconds": [0, 0]}}
    first_key = uid()
    response = post(ordinary_api, f"{route}/submit", request, first_key)
    assert response.status_code == 201
    [created] = response.json()["tasks"]
    assert created["created"]
    assert created["snapshot"]["target"] == preview["target"]
    task_id = created["task_id"]

    platform["calls"].clear()
    platform["behavior"] = "normal" if fault == "unwritable_result" else "drop_response"
    platform["archives_pending"] = True
    archive_pages = 1
    if fault in ("multiple_matches", "incomplete_pages"):
        platform["archives_pending"] = False
        platform["archive_ids"] = [123, 124]
    if fault == "incomplete_pages":
        platform["archive_page_size"] = 1
        platform["archive_ids"] = [123, 124, 125, 126]
        archive_pages = 3
    store = ExecutionStore(service.database)
    store.register()
    attempt = store.claim()
    execution = service.database.config.data_dir / "executions" / attempt["id"]
    if fault == "unwritable_result":

        def block_result(point):
            if point == "after_handoff":
                (execution / "result.json").mkdir()

        Supervisor(store, block_result).execute(attempt)
        assert (execution / "result.json").is_dir()
        assert (execution / "event-000005.json").is_file()  # Accepted response was persisted.
    elif fault == "response_timeout":
        arrived, release = Event(), Event()
        platform.update(behavior=fault, submit_arrived=arrived, release_submit=release)
        start = time.monotonic()
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(Supervisor(store).execute, attempt)
            try:
                assert arrived.wait(15)
                initial = service.task(task_id)["attempt"]
                latest = initial
                deadline = time.monotonic() + 10
                while latest["heartbeat_at"] <= initial["heartbeat_at"] + 2:
                    assert not pending.done() and time.monotonic() < deadline
                    time.sleep(0.05)
                    latest = service.task(task_id)["attempt"]
                assert latest["status"] == "RUNNING"
                pending.result(timeout=75)
                assert time.monotonic() - start >= 59
            finally:
                release.set()
    else:
        Supervisor(store).execute(attempt)
    uncertain = service.task(task_id)
    assert uncertain["status"] == "UNCERTAIN" and uncertain["receipt"] is None
    assert uncertain["attempt_count"] == 1 and uncertain["attempt"]["exit_confirmed"]
    if fault == "unwritable_result":
        assert uncertain["attempt"]["result"] is None
    else:
        assert uncertain["attempt"]["result"]["submission_state"] == "unknown"
    [automatic_query] = ordinary_api.get(f"/api/v1/tasks/{task_id}/queries").json()["items"]
    assert automatic_query["status"] == "FINISHED"
    assert automatic_query["error"] == "query_inconclusive"
    query_path = (
        service.database.config.data_dir / "queries" / automatic_query["id"] / "result.json"
    )
    expected_query_error = {
        "multiple_matches": "QUERY_MULTIPLE_MATCHES",
        "incomplete_pages": "QUERY_INCOMPLETE",
    }.get(fault, "QUERY_NO_MATCH")
    assert json.loads(query_path.read_text())["error"] == {"code": expected_query_error}
    [posted] = platform["submissions"]
    assert posted["is_only_self"] == 0 and posted["space_hidden"] == 2

    for replay_key in (first_key, uid()):
        replay = post(ordinary_api, f"{route}/submit", request, replay_key)
        assert replay.status_code == 201
        assert [task["task_id"] for task in replay.json()["tasks"]] == [task_id]
    restarted_store = ExecutionStore(service.database)
    restarted_store.register()
    assert restarted_store.claim() is None

    platform["archives_pending"] = False
    platform["archive_ids"] = [123]
    response = post(ordinary_api, f"/tasks/{task_id}/query", {})
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["error"] is None and result["result"]["query_verified"]
    assert result["result"]["video_keys"] == [video["filename"] for video in posted["videos"]]
    [final_task] = ordinary_api.get("/api/v1/tasks").json()["items"]
    assert final_task["id"] == task_id and final_task["status"] == "SUCCEEDED"
    final_task = service.task(task_id)
    assert final_task["attempt_count"] == 1 and final_task["attempt"]["status"] == "UNCERTAIN"
    assert final_task["receipt"]["source"] == "bilibili-query"
    paths = [urlsplit(call).path for call in platform["calls"]]
    assert paths.count("/x/web/archives") == archive_pages + 1
    add_paths = [path for path in paths if "/add" in path]
    assert add_paths == ["/x/vu/web/add/v3"]
    assert len(platform["submissions"]) == 1 and restarted_store.claim() is None


@pytest.mark.parametrize(("disconnects", "budget"), [(1, 2), (99, 2), (99, 1)])
def test_three_part_p2_disconnect_only_retries_before_submission(
    real_bilibili, ordinary_api, bilibili_work, disconnects, budget
):
    service, (_, receiver, _) = real_bilibili
    directory, manifest = bilibili_work(publish_mode="self_only")
    (directory / "third.mp4").write_bytes(b"distinct third part")
    manifest["assets"]["videos"].append(
        {"id": "v3", "path": "third.mp4", "metadata": {"title": "第三 P"}}
    )
    manifest["upload_units"][0]["videos"].append("v3")
    save_manifest(directory, manifest)
    assert (
        post(
            ordinary_api, "/works", {"directory": str(directory), "manifest": manifest}
        ).status_code
        == 201
    )
    route = f"/works/{manifest['work']['id']}/submit"
    response = post(
        ordinary_api,
        route,
        {
            "retry_policy": {
                "max_attempts": budget,
                "retry_delays_seconds": [0] * (budget - 1),
            }
        },
    )
    assert response.status_code == 201, response.text
    task_id = response.json()["tasks"][0]["task_id"]

    class Disconnect(dict):
        def __getitem__(self, name):
            if name == "status":
                # The fixture has read this chunk. Drop that socket before writing any reply.
                raise ConnectionResetError("expected loopback P2 interruption")
            return super().__getitem__(name)

    fault = Disconnect(path="/bucket/key2.mp4", step="chunk", remaining=disconnects)
    receiver["bucket_fault"] = fault
    store = ExecutionStore(service.database)
    store.register()
    first = store.claim()
    assert first["task_id"] == task_id
    Supervisor(store).execute(first)
    current = service.task(task_id)
    assert fault["remaining"] < disconnects
    if disconnects > 1:
        assert not receiver["submissions"]
        assert current["attempt_count"] == 1
        assert current["attempt"]["exit_confirmed"]
        assert current["attempt"]["result"]["submission_state"] == "not_submitted"
        if budget == 1:
            assert current["status"] == "FAILED" and store.claim() is None
            return
        second = store.claim()
        assert second["task_id"] == task_id and second["id"] != first["id"]
        Supervisor(store).execute(second)
        current = service.task(task_id)
    assert current["status"] == "SUCCEEDED"
    assert current["attempt_count"] == (1 if disconnects == 1 else 2)
    [posted] = receiver["submissions"]
    assert posted["is_only_self"] == 1
    assert [video["title"] for video in posted["videos"]] == ["第一 P", "第二 P", "第三 P"]
    assert store.claim() is None


def test_version_mismatch_cannot_replace_active_engine_or_start_old_snapshot(
    real_bilibili, bilibili_work, tmp_path
):
    service, (_, platform, _) = real_bilibili
    database = service.database
    current = database.config.bilibili
    tasks = []
    for _ in range(2):
        directory, manifest = bilibili_work(single=True)
        service.registration(uid(), Registration(directory=str(directory), manifest=manifest))
        [task] = service.submit(manifest["work"]["id"], uid(), Submission())[1]["tasks"]
        tasks.append(task["task_id"])

    other_directory = tmp_path / "other-build"
    other_directory.mkdir()
    other_exe = other_directory / current.executable.name
    shutil.copyfile(current.executable, other_exe)
    other_caps = other_directory / "capabilities.json"
    other_build = "other-release-fixture"
    other_caps.write_text(json.dumps({**current.capabilities(), "engine_build_id": other_build}))
    other = Database(
        replace(
            database.config,
            bilibili=replace(
                current,
                executable=other_exe,
                build_id=other_build,
                capabilities_file=other_caps,
            ),
        )
    )
    arrived, release = Event(), Event()
    platform.update(behavior="hold_response", submit_arrived=arrived, release_submit=release)
    store = ExecutionStore(database)
    store.register()
    first = store.claim()
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(Supervisor(store).execute, first)
        try:
            assert arrived.wait(15)
            assert len(platform["submissions"]) == 1
            switch = ExecutionStore(other)
            switch.register()
            second = switch.claim()
            assert {first["task_id"], second["task_id"]} == set(tasks)
            calls_before = len(platform["calls"])
            Supervisor(switch).execute(second)
            blocked = service.task(second["task_id"])
            assert blocked["status"] == "FAILED"
            assert blocked["attempt"]["error"] == "engine_incompatible"
            assert blocked["attempt"]["handed_off_at"] is None
            assert len(platform["calls"]) == calls_before
            active = service.task(first["task_id"])
            assert active["status"] == "RUNNING"
            assert active["attempt"]["execution"]["engine_executable"] == str(current.executable)
        finally:
            release.set()
            other.close()
        pending.result(timeout=15)
    assert service.task(first["task_id"])["status"] == "SUCCEEDED"
    assert len(platform["submissions"]) == 1


def test_worker_renews_lease_while_rust_waits_for_submit_lock(real_bilibili, bilibili_work):
    import msvcrt

    service, (_, platform, _) = real_bilibili
    database = service.database
    directory, manifest = bilibili_work(single=True)
    service.registration(uid(), Registration(directory=str(directory), manifest=manifest))
    [submitted] = service.submit(manifest["work"]["id"], uid(), Submission())[1]["tasks"]
    task_id = submitted["task_id"]
    store = ExecutionStore(database)
    store.register()
    attempt = store.claim()
    lock = database.config.bilibili.state_root / "locks" / "bilibili-42-submit.lock"
    with lock.open("a+b") as held, ThreadPoolExecutor(max_workers=1) as pool:
        held.seek(0)
        msvcrt.locking(held.fileno(), msvcrt.LK_NBLCK, 1)
        pending = pool.submit(Supervisor(store).execute, attempt)
        try:
            deadline = time.monotonic() + 15
            started = service.task(task_id)["attempt"]
            while started["phase"] != "waiting_submit":
                assert not pending.done() and time.monotonic() < deadline
                time.sleep(0.05)
                started = service.task(task_id)["attempt"]
            latest = started
            deadline = time.monotonic() + 10
            while latest["heartbeat_at"] <= started["heartbeat_at"] + database.config.lease_seconds:
                assert not pending.done() and time.monotonic() < deadline
                time.sleep(0.05)
                latest = service.task(task_id)["attempt"]
            assert latest["phase"] == "waiting_submit" and platform["submissions"] == []
        finally:
            msvcrt.locking(held.fileno(), msvcrt.LK_UNLCK, 1)
        pending.result(timeout=15)
    assert service.task(task_id)["status"] == "SUCCEEDED"
    assert len(platform["submissions"]) == 1
