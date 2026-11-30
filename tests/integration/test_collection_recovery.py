import multiprocessing
import os
from threading import Event

import pytest
from sqlalchemy import select, update

from conftest import save_manifest
from test_bilibili_real_engine import (
    real_bilibili as real_bilibili,
    bilibili_work as bilibili_work,
    ordinary_api as ordinary_api,
    post,
)
from upload_platform.application.contracts import ResolutionRequest, CollectionCandidate
from upload_platform.application.remote_queries import RemoteQueries
from upload_platform.application.submissions import version
from upload_platform.domain.core import uid
from upload_platform.execution.collection_worker import CollectionWorker
from upload_platform.execution.leases import ExecutionStore
from upload_platform.execution.runtime import Supervisor
from upload_platform.infrastructure import database as db

pytestmark = pytest.mark.skipif(
    not os.getenv("BUE_TEST_EXECUTABLE") or not os.getenv("BUE_HTTP_TEST_MODULE"),
    reason="requires Rust fixture engine and HTTP fixture",
)


def enqueue(work, api, independent=False):
    directory, manifest = work()
    manifest["work"]["collection_name"] = "验收合集"
    if independent:
        manifest["upload_units"][0]["mode"] = "independent"
    save_manifest(directory, manifest)
    path = directory / "upload.yaml"
    body = {
        "manifest_path": str(path),
        "asset_root": str(directory),
        "expected_version": version(path.read_bytes()),
    }
    key = uid()
    accepted = post(api, "/submissions", body, key)
    assert accepted.status_code == 201, accepted.text
    return accepted.json(), key, body


def run_once(config):
    database = db.Database(config)
    try:
        CollectionWorker(database).tick()
    finally:
        database.close()


def test_unresolved_creation_in_another_account(real_bilibili, bilibili_work, ordinary_api):
    from sqlalchemy import insert

    service, (_, remote, _) = real_bilibili
    accepted, _, _ = enqueue(bilibili_work, ordinary_api)
    other_account = uid()
    with service.database.transaction() as conn:
        conn.execute(
            insert(db.accounts).values(
                id=other_account,
                reference="bilibili:43",
                platform="bilibili",
                display_name="另一账号",
                status="ACTIVE",
                concurrency_limit=1,
                remote_user_id="43",
                credential_reference="fixture:other",
            )
        )
        conn.execute(
            insert(db.collection_creations).values(
                id=uid(), account_id=other_account, name="验收合集"
            )
        )
    store = ExecutionStore(service.database)
    store.register()
    Supervisor(store).execute(store.claim())
    CollectionWorker(service.database).tick()
    assert service.task(accepted["task_ids"][0])["collection"]["state"] == "joined"
    assert len(remote["seasons"]) == 1
    with service.database.read() as conn:
        separate = db.one(
            conn,
            select(db.collection_creations).where(
                db.collection_creations.c.account_id == other_account
            ),
        )
        assert separate["season_id"] is None


def test_new_round_excludes_historical_failure(real_bilibili, bilibili_work, ordinary_api):
    service, (_, remote, _) = real_bilibili
    accepted, key, _ = enqueue(bilibili_work, ordinary_api)
    (original,) = accepted["task_ids"]
    remote.update(separate_archives=True, reject_add=True)
    store = ExecutionStore(service.database)
    store.register()
    Supervisor(store).execute(store.claim())
    worker = CollectionWorker(service.database)
    worker.tick()
    assert service.work(accepted["work_id"])["collection_counts"] == {"failed": 1}
    resubmitted = post(ordinary_api, f"/tasks/{original}/resubmit", {})
    assert resubmitted.status_code == 201, resubmitted.text
    remote["reject_add"] = False
    Supervisor(store).execute(store.claim())
    worker.tick()
    assert service.work(accepted["work_id"])["collection_counts"] == {"joined": 1}
    original_status = ordinary_api.get(
        "/api/v1/submissions/status", headers={"Idempotency-Key": key}
    ).json()
    assert [t["task_id"] for t in original_status["tasks"]] == [original]
    assert original_status["tasks"][0]["collection"]["state"] == "failed"


def test_browser_submission_status_and_collection_views(real_bilibili, bilibili_work, monkeypatch):
    import json
    import socket
    import subprocess
    import sys
    import time
    from pathlib import Path
    from dataclasses import replace
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    import uvicorn
    from playwright.sync_api import sync_playwright, expect
    from upload_platform.api.app import create_app

    chrome = os.getenv("UPLOAD_PLATFORM_TEST_CHROME")
    if not chrome:
        pytest.skip("requires Chrome")
    service, (_, remote, _) = real_bilibili
    directory, manifest = bilibili_work()
    name = "验收合集"
    manifest["work"]["collection_name"] = name
    manifest["upload_units"][0]["mode"] = "independent"
    save_manifest(directory, manifest)
    path = directory / "upload.yaml"
    body = {
        "manifest_path": str(path),
        "asset_root": str(directory),
        "expected_version": version(path.read_bytes()),
    }
    api_socket = socket.socket()
    api_socket.bind(("127.0.0.1", 0))
    origin = f"http://127.0.0.1:{api_socket.getsockname()[1]}"
    database = service.database
    config = replace(
        database.config,
        api_url=origin,
        dashboard_dir=Path(__file__).resolve().parents[2] / "web/dist",
    )
    monkeypatch.setattr(database, "config", config)
    web = uvicorn.Server(
        uvicorn.Config(
            create_app(config, database, service), log_level="error", proxy_headers=False
        )
    )
    api_thread = Thread(target=lambda: web.run(sockets=[api_socket]), daemon=True)
    api_thread.start()

    class Caller(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"<!doctype html><title>External submitter</title>")

    caller = ThreadingHTTPServer(("127.0.0.1", 0), Caller)
    caller_thread = Thread(target=caller.serve_forever, daemon=True)
    caller_thread.start()
    caller_url = f"http://127.0.0.1:{caller.server_port}"
    remote.update(separate_archives=True, seasons=[(11, name), (12, name)])
    try:
        deadline = time.monotonic() + 10
        while not web.started and time.monotonic() < deadline:
            time.sleep(0.05)
        assert web.started
        with sync_playwright() as p:
            browser = p.chromium.launch(executable_path=chrome)
            ctx = browser.new_context()
            external = ctx.new_page()
            external.goto(caller_url)
            key = uid()

            def request(subpath, payload=None):
                return external.evaluate(
                    """async ([url,body]) => {
                  const headers={'Idempotency-Key':localStorage.getItem('key')};
                  const options={method: body ? 'POST':'GET',headers};
                  if (body) {headers['Content-Type']='application/json';options.body=JSON.stringify(body)}
                  const response=await fetch(url,options);
                  return [response.status, await response.json()];
                }""",
                    [origin + "/api/v1/submissions" + subpath, payload],
                )

            external.evaluate("key=>localStorage.setItem('key',key)", key)
            code, accepted = request("", body)
            assert code == 201, accepted
            external.close()
            external = ctx.new_page()
            external.goto(caller_url)
            assert request("/result") == [200, accepted]
            assert all(
                t["collection"]["state"] == "awaiting_upload"
                for t in request("/status")[1]["tasks"]
            )
            store = ExecutionStore(database)
            store.register()
            for _ in accepted["task_ids"]:
                Supervisor(store).execute(store.claim())
            worker = CollectionWorker(database)
            worker.tick()
            (pending,) = [
                t for t in request("/status")[1]["tasks"] if t["collection"]["state"] == "pending"
            ]
            tid = pending["task_id"]
            page = ctx.new_page()

            def views(label, count):
                page.goto(origin + "/tasks")
                expect(page.get_by_text(label, exact=True).first).to_be_visible()
                page.goto(origin + "/tasks/" + tid)
                expect(page.get_by_text(label, exact=True).first).to_be_visible()
                page.goto(origin + "/works/" + accepted["work_id"])
                expect(page.get_by_text(count, exact=False).first).to_be_visible()

            views("已投稿，待归集", "待归集 1")
            remote["hidden_member"] = pending["aid"]
            worker.tick()
            views("已投稿，归集待核对", "归集待核对 1")
            remote["reject_members"] = True
            make_due(database)
            worker.tick()
            views("已投稿，归集失败", "归集失败 1")
            (failed,) = [t for t in request("/status")[1]["tasks"] if t["task_id"] == tid]
            assert failed["collection"]["error"] and "第一个" in failed["collection"]["notice"]
            cli = subprocess.check_output(
                [sys.executable, "-m", "upload_platform", "--json", "task", "status", tid],
                env={**os.environ, "PYTHONUTF8": "1", "UPLOAD_PLATFORM_API_URL": origin},
                encoding="utf-8",
                timeout=20,
            )
            cli_task = json.loads(cli)
            assert cli_task["collection"]["error"] == failed["collection"]["error"]
            remote.update(hidden_member=None, reject_members=False)
            page.goto(origin + "/tasks/" + tid)
            with page.expect_response(lambda r: r.url.endswith("/collection/retry")) as res:
                page.get_by_role("button", name="重试加入合集").click()
            assert res.value.status == 200
            worker.tick()
            views("已投稿，已加入", "已加入 2")
            final = request("/status")[1]["tasks"]
            assert sorted(t["aid"] for t in final) == [123, 124] and all(
                t["collection"]["season_id"] == 11 for t in final
            )
            assert request("/result") == [200, accepted] and len(remote["submissions"]) == 2
            external.evaluate("key=>localStorage.setItem('key',key)", uid())
            assert request("/status")[0] == 404
            browser.close()
    finally:
        caller.shutdown()
        caller.server_close()
        web.should_exit = True
        api_thread.join(10)
        api_socket.close()


def make_due(database):
    with database.transaction() as conn:
        conn.execute(update(db.collection_jobs).values(due=0))


def resolve_and_exit(config, tid, key, request, stage):
    from upload_platform.application.service import Service

    def exit_at(point):
        if point == stage:
            os._exit(76)

    database = db.Database(config)
    Service(database, fault=exit_at).resolve(tid, key, request)


@pytest.mark.parametrize("stage", ["before_commit", "after_commit"])
def test_receipt_and_collection_survive_process_exit(
    real_bilibili, bilibili_work, ordinary_api, stage
):
    service, (_, remote, _) = real_bilibili
    accepted, _, _ = enqueue(bilibili_work, ordinary_api)
    (tid,) = accepted["task_ids"]
    remote.update(behavior="drop_response", archives_pending=True)
    store = ExecutionStore(service.database)
    store.register()
    Supervisor(store).execute(store.claim())
    request = ResolutionRequest(
        conclusion="succeeded",
        reason="已核实原稿",
        evidence_refs=["manual:examined"],
        expected_task_version=service.task(tid)["version"],
    )
    key = uid()
    proc = multiprocessing.get_context("spawn").Process(
        target=resolve_and_exit, args=(service.database.config, tid, key, request, stage)
    )
    proc.start()
    proc.join(20)
    try:
        assert proc.exitcode == 76
    finally:
        if proc.is_alive():
            proc.terminate()
            proc.join()
    with service.database.read() as conn:
        expected = int(stage == "after_commit")
        assert len(db.many(conn, select(db.receipts))) == expected
        assert len(db.many(conn, select(db.collection_jobs))) == expected
    service.resolve(tid, key, request)
    remote["archives_pending"] = False
    RemoteQueries(service).query(tid, uid(), CollectionCandidate(aid=123))
    CollectionWorker(service.database).tick()
    assert service.task(tid)["collection"]["state"] == "joined"
    assert len(remote["submissions"]) == 1


@pytest.mark.parametrize("name", [None, "  ", 42])
def test_invalid_collection_name(bilibili_work, ordinary_api, name):
    directory, manifest = bilibili_work()
    manifest["work"]["collection_name"] = name
    save_manifest(directory, manifest)
    path = directory / "upload.yaml"
    response = post(
        ordinary_api,
        "/submissions",
        {
            "manifest_path": str(path),
            "asset_root": str(directory),
            "expected_version": version(path.read_bytes()),
        },
        uid(),
    )
    assert response.status_code in (400, 422) and "collection_name" in response.text


@pytest.mark.parametrize("manual", [True, False])
def test_query_or_manual_confirmation_enqueues_once(
    real_bilibili, bilibili_work, ordinary_api, manual
):
    service, (_, remote, _) = real_bilibili
    receipt, _, _ = enqueue(bilibili_work, ordinary_api)
    (tid,) = receipt["task_ids"]
    remote.update(behavior="drop_response", archives_pending=True)
    store = ExecutionStore(service.database)
    store.register()
    Supervisor(store).execute(store.claim())
    task = service.task(tid)
    assert task["status"] == "UNCERTAIN"
    remote["archives_pending"] = False
    queries = RemoteQueries(service)
    if manual:
        key = uid()
        request = ResolutionRequest(
            conclusion="succeeded",
            reason="人工确认已受理",
            evidence_refs=["manual:examined"],
            expected_task_version=task["version"],
        )
        assert service.resolve(tid, key, request) == service.resolve(tid, key, request)
        assert service.task(tid)["collection"]["state"] == "needs_id"
        CollectionWorker(service.database).tick()
        assert not any("/creative/web/season" in path for path in remote["calls"])
        remote["unrelated_aids"] = [456]
        assert queries.query(tid, uid(), CollectionCandidate(aid=456))[1]["result"] is None
        assert service.task(tid)["collection"]["state"] == "needs_id"
    key = uid()
    candidate = CollectionCandidate(aid=123) if manual else None
    assert queries.query(tid, key, candidate) == queries.query(tid, key, candidate)
    remote["seasons"] = [(10, "验收合集")]
    CollectionWorker(service.database).tick()
    assert service.task(tid)["collection"]["state"] == "joined"
    assert len(remote["submissions"]) == 1
    with service.database.read() as conn:
        assert (
            len(db.many(conn, select(db.receipts)))
            == len(db.many(conn, select(db.collection_jobs)))
            == 1
        )


def test_worker_death_during_shared_create(real_bilibili, bilibili_work, ordinary_api):
    service, (_, remote, _) = real_bilibili
    accepted, _, _ = enqueue(bilibili_work, ordinary_api, independent=True)
    remote["separate_archives"] = True
    store = ExecutionStore(service.database)
    store.register()
    for _ in accepted["task_ids"]:
        Supervisor(store).execute(store.claim())
    entered, release = Event(), Event()
    remote["hold_create"] = (entered, release)
    proc = multiprocessing.get_context("spawn").Process(
        target=run_once, args=(service.database.config,)
    )
    proc.start()
    try:
        assert entered.wait(25)
        CollectionWorker(service.database).tick()
        assert len(remote["seasons"]) == 1
        proc.terminate()
        proc.join(10)
        assert not proc.is_alive()
    finally:
        release.set()
        if proc.is_alive():
            proc.terminate()
            proc.join()
    for _ in accepted["task_ids"]:
        CollectionWorker(service.database).tick()
    assert all(service.task(t)["collection"]["state"] == "uncertain" for t in accepted["task_ids"])
    assert len(remote["seasons"]) == 1
    remote["hide_seasons"] = False
    make_due(service.database)
    for _ in accepted["task_ids"]:
        CollectionWorker(service.database).tick()
    assert sorted(remote["members"][101]) == [123, 124]
    assert sum(path.split("?")[0].endswith("/season/add") for path in remote["calls"]) == 1
    assert len(remote["submissions"]) == 2 and service.work(accepted["work_id"])[
        "collection_counts"
    ] == {"joined": 2}
