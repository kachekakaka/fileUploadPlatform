import multiprocessing
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event

import httpx
import pytest
from sqlalchemy import select, update

from conftest import live_api, save_manifest
from helpers.engine_isolation import isolate, lock_engine_image
from test_bilibili_real_engine import (
    real_bilibili as real_bilibili,
    bilibili_work as bilibili_work,
    ordinary_api as ordinary_api,
    post,
)
from upload_platform.application.contracts import (
    ResolutionRequest,
    CollectionCandidate,
    Registration,
    Submission,
)
from upload_platform.application.remote_queries import RemoteQueries
from upload_platform.application.submissions import version
from upload_platform.domain.core import uid
from upload_platform.execution.collection_worker import CollectionWorker, EngineCollection
from upload_platform.execution.leases import ExecutionStore
from upload_platform.execution.runtime import Supervisor, Worker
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


def run_until_stopped(config, stop):
    database = db.Database(config)
    try:
        Worker(database, stop=stop).run()
    finally:
        database.close()


@pytest.mark.parametrize("known", [True, False], ids=["relogin", "add-same-mid"])
@pytest.mark.parametrize("cancel", [False, True], ids=["continue", "cancel"])
def test_browser_login_waits_for_collection(
    real_bilibili, bilibili_work, work_factory, known, cancel
):
    chrome = os.getenv("UPLOAD_PLATFORM_TEST_CHROME")
    if not chrome:
        pytest.skip("requires Chrome")
    from playwright.sync_api import sync_playwright, expect

    service, (_, remote, _) = real_bilibili
    database = service.database
    remote.update(seasons=[(7, "验收合集")], separate_archives=True)
    entered, release = Event(), Event()

    class PausedRead(EngineCollection):
        def __call__(self, action, job, **kwargs):
            if action == "find":
                entered.set()
                assert release.wait(60)
            return super().__call__(action, job, **kwargs)

    with (
        live_api(service) as origin,
        httpx.Client(
            base_url=origin, trust_env=False, headers={"X-Upload-Platform-Client": "cli-v1"}
        ) as api,
        sync_playwright() as playwright,
        ThreadPoolExecutor(1) as pool,
    ):
        accepted, _, _ = enqueue(bilibili_work, api)
        (task_id,) = accepted["task_ids"]
        store = ExecutionStore(database)
        store.register()
        Supervisor(store).execute(store.claim())
        original = service.task(task_id)
        assert original["status"] == "SUCCEEDED"
        account_id = original["account_id"]
        with database.read() as conn:
            before = db.get(conn, db.accounts, account_id)
        browser = playwright.chromium.launch(executable_path=chrome)
        page = browser.new_page()
        collection = pool.submit(CollectionWorker(database, PausedRead).tick)
        try:
            assert entered.wait(15)
            page.goto(origin + "/accounts")
            page.get_by_role(
                "button", name="重新扫码" if known else "添加 Bilibili 账号", exact=True
            ).click()
            with page.expect_response(
                lambda r: r.url.endswith("/account-login-sessions") and r.request.method == "POST"
            ) as response:
                page.get_by_role(
                    "button", name="为选中账号开始扫码" if known else "开始扫码", exact=True
                ).click()
            assert response.value.status == 202
            session = response.value.json()["session_id"]
            expect(
                page.get_by_text("等待正在执行的任务" if known else "等待账号可用", exact=True)
            ).to_be_visible(timeout=20000)
            with database.read() as conn:
                assert db.get(conn, db.accounts, account_id) == before
                assert conn.scalar(
                    select(db.collection_jobs.c.owner).where(
                        db.collection_jobs.c.task_id == task_id
                    )
                )
                assert (
                    conn.scalar(
                        select(db.account_blocks.c.owner).where(
                            db.account_blocks.c.account_id == account_id
                        )
                    )
                    == session
                )
            directory, manifest = work_factory()
            service.registration(uid(), Registration(directory=str(directory), manifest=manifest))
            another = service.submit(manifest["work"]["id"], uid(), Submission())[1]["tasks"][0]
            claimed = store.claim()
            assert claimed["task_id"] == another["task_id"]
            assert service.task(claimed["task_id"])["account_id"] != account_id
            Supervisor(store).execute(claimed)
            assert service.task(claimed["task_id"])["status"] == "SUCCEEDED"
            if cancel:
                page.get_by_role("button", name="取消扫码", exact=True).click()
                expect(page.get_by_text("已取消", exact=True)).to_be_visible(timeout=20000)
            release.set()
            collection.result(timeout=20)
            if not cancel:
                expect(page.get_by_text("登录完成", exact=True)).to_be_visible(timeout=20000)
            done = api.get("/api/v1/account-login-sessions/" + session).json()
            assert done["outcome"] == ("cancelled" if cancel else "succeeded")
            assert service.task(task_id)["collection"]["state"] == "joined"
            with database.read() as conn:
                after = db.get(conn, db.accounts, account_id)
                assert after["version"] == before["version"] + (0 if cancel else 1)
                assert (after["credential_reference"] == before["credential_reference"]) == cancel
                assert (
                    db.many(
                        conn,
                        select(db.account_blocks).where(
                            db.account_blocks.c.account_id == account_id
                        ),
                    )
                    == []
                )
                operations = db.many(conn, select(db.account_maintenance))
                assert [op["id"] for op in operations if op["execution"].get("login_session")] == [
                    session
                ]
        finally:
            release.set()
            browser.close()


@pytest.mark.parametrize("lose_reply", [False, True])
def test_worker_shutdown_drains_inflight_collection(
    real_bilibili, bilibili_work, ordinary_api, lose_reply
):
    service, (_, remote, _) = real_bilibili
    accepted, _, _ = enqueue(bilibili_work, ordinary_api, independent=True)
    entered, release = Event(), Event()

    class SlowMembers(list):
        def append(self, aid):
            entered.set()
            if not release.wait(30):
                raise TimeoutError("test did not release the in-flight add")
            super().append(aid)

    remote.update(
        seasons=[(7, "验收合集")],
        members={107: SlowMembers()},
        separate_archives=True,
        drop_add=lose_reply,
    )
    config = service.database.config
    # Finish the prerequisite uploads with a normal lease; shorten only the drain check.
    setup_db = db.Database(
        replace(config, lease_seconds=30, handshake_timeout=15, execution_timeout=60)
    )
    try:
        store = ExecutionStore(setup_db)
        store.register()
        for _ in accepted["task_ids"]:
            Supervisor(store).execute(store.claim())
    finally:
        setup_db.close()
    assert all(service.task(t)["status"] == "SUCCEEDED" for t in accepted["task_ids"])
    ctx = multiprocessing.get_context("spawn")
    stop = ctx.Event()
    proc = ctx.Process(target=run_until_stopped, args=(config, stop))
    proc.start()
    try:
        assert entered.wait(35)
        stop.set()
        proc.join(config.lease_seconds + 1)
        assert proc.is_alive(), "Worker exited while the engine was still adding the archive"
        with service.database.read() as conn:
            assert (
                conn.scalar(select(db.workers.c.status).where(db.workers.c.pid == proc.pid))
                == "RUNNING"
            )
        release.set()
        proc.join(25)
        assert proc.exitcode == 0
    finally:
        stop.set()
        release.set()
        if proc.is_alive():
            proc.terminate()
            proc.join()
    with service.database.read() as conn:
        assert (
            conn.scalar(select(db.workers.c.status).where(db.workers.c.pid == proc.pid))
            == "STOPPED"
        )
    states = sorted(service.task(t)["collection"]["state"] for t in accepted["task_ids"])
    assert states == sorted(["uncertain" if lose_reply else "joined", "pending"])
    assert len(remote["members"][107]) == sum("/season/switch" in p for p in remote["calls"]) == 1
    assert len(remote["submissions"]) == 2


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


def test_browser_submission_status_and_collection_views(real_bilibili, bilibili_work):
    chrome = os.getenv("UPLOAD_PLATFORM_TEST_CHROME")
    if not chrome:
        pytest.skip("requires Chrome")
    import json
    import subprocess
    import sys
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from playwright.sync_api import sync_playwright, expect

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
    database = service.database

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
        with live_api(service) as origin, sync_playwright() as p:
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
            cli_cfg = database.config.data_dir / "cli-config.json"
            cli_cfg.write_text(
                json.dumps({"data_dir": str(database.config.data_dir), "api_url": origin}),
                encoding="utf-8",
            )
            cli = subprocess.check_output(
                [
                    sys.executable,
                    "-m",
                    "upload_platform",
                    "--json",
                    "--config",
                    str(cli_cfg),
                    "task",
                    "status",
                    tid,
                ],
                env={
                    **{
                        k: v
                        for k, v in os.environ.items()
                        if not k.upper().startswith("UPLOAD_PLATFORM_")
                    },
                    "PYTHONUTF8": "1",
                },
                encoding="utf-8",
                timeout=20,
            )
            cli_task = json.loads(cli)
            assert cli_task["collection"]["error"] == failed["collection"]["error"]
            remote.update(hidden_member=None, reject_members=False)
            page.goto(origin + "/tasks/" + tid)
            with page.expect_response(lambda r: r.url.endswith("/collection/retry")) as res:
                page.get_by_role("button", name="我已核实未加入，补办原稿件").click()
            assert res.value.status == 200
            worker.tick()
            views("已投稿，已加入", "已加入 2")
            assert sum("/season/switch" in path for path in remote["calls"]) == 2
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


def make_due(database):
    with database.transaction() as conn:
        conn.execute(update(db.collection_jobs).values(due=0))


def exit_before_add_handoff(config, marked):
    class InterruptedEngine(EngineCollection):
        def __call__(self, action, job, **kwargs):
            if action == "add":
                if marked:
                    kwargs["before_send"]()
                os._exit(76)
            return super().__call__(action, job, **kwargs)

    CollectionWorker(db.Database(config), remote=InterruptedEngine).tick()


@pytest.mark.parametrize("marked", [False, True, "legacy"])
def test_worker_death_before_add_handoff(real_bilibili, bilibili_work, ordinary_api, marked):
    service, (_, remote, _) = real_bilibili
    accepted, _, _ = enqueue(bilibili_work, ordinary_api)
    (tid,) = accepted["task_ids"]
    remote["seasons"] = [(7, "验收合集")]
    store = ExecutionStore(service.database)
    store.register()
    Supervisor(store).execute(store.claim())
    proc = multiprocessing.get_context("spawn").Process(
        target=exit_before_add_handoff, args=(service.database.config, marked)
    )
    proc.start()
    try:
        proc.join(25)
        assert proc.exitcode == 76
    finally:
        if proc.is_alive():
            proc.terminate()
            proc.join()
    assert not any("/season/switch" in p for p in remote["calls"])
    if marked == "legacy":
        # Version 5 databases from before this repair stored {} for the dispatch event.
        with service.database.transaction() as conn:
            changed = conn.execute(
                update(db.events)
                .where(
                    db.events.c.task_id == tid,
                    db.events.c.payload["add_sent"].as_boolean().is_(True),
                )
                .values(payload={})
            )
            assert changed.rowcount == 1
    run_once(service.database.config)
    if marked:
        path = f"/tasks/{tid}/collection/retry"
        assert service.task(tid)["collection"]["state"] == "uncertain"
        assert post(ordinary_api, path, {}).status_code == 200
        run_once(service.database.config)
        assert not any("/season/switch" in p for p in remote["calls"])

        def get_sequence():
            detail = ordinary_api.get(f"/api/v1/tasks/{tid}").json()
            return detail["available_actions"]["collection/retry"]["confirmation_sequence"]

        original = {"confirmed_absent_at_sequence": get_sequence()}
        key = uid()
        assert post(ordinary_api, path, original, key).status_code == 200
        assert post(ordinary_api, path, original, key).status_code == 200
        with service.database.read() as conn:
            audit = conn.scalars(
                select(db.events.c.payload).where(
                    db.events.c.task_id == tid, db.events.c.type == "collection.absence_confirmed"
                )
            ).one()
            assert audit == {**original, "aid": 123, "season_id": 7}
        # A second dispatch loses its reply and membership takes time to become visible.
        remote.update(drop_add=True, hidden_member=123)
        run_once(service.database.config)
        assert get_sequence() != original["confirmed_absent_at_sequence"]
        assert post(ordinary_api, path, original).status_code == 409
        assert post(ordinary_api, path, {}).status_code == 200
        run_once(service.database.config)
        assert service.task(tid)["collection"]["state"] == "uncertain"
        remote["hidden_member"] = None
        make_due(service.database)
        run_once(service.database.config)
    assert service.task(tid)["collection"]["state"] == "joined"
    assert remote["members"][107] == [123]
    assert sum("/season/switch" in p for p in remote["calls"]) == len(remote["submissions"]) == 1


@pytest.mark.parametrize("renamed", [False, True])
def test_old_collection_disappears_from_list(real_bilibili, bilibili_work, ordinary_api, renamed):
    service, (_, remote, _) = real_bilibili
    accepted, _, _ = enqueue(bilibili_work, ordinary_api, independent=True)
    remote["separate_archives"] = True
    store = ExecutionStore(service.database)
    store.register()
    for _ in accepted["task_ids"]:
        Supervisor(store).execute(store.claim())
    worker = CollectionWorker(service.database)
    worker.tick()
    ((sid, name),) = remote["seasons"]
    make_due(service.database)  # The successful join is older than the former 10-minute cutoff.
    remote["hide_seasons"] = True
    worker.tick()
    assert remote["seasons"] == [(sid, name)]
    results = [service.task(t)["collection"] for t in accepted["task_ids"]]
    (waiting,) = [result for result in results if result["state"] != "joined"]
    assert waiting["state"] == "uncertain"
    if renamed:
        remote["seasons"] = [(sid, "已改名")]
    remote["hide_seasons"] = False
    make_due(service.database)
    run_once(service.database.config)
    assert all(service.task(t)["collection"]["state"] == "joined" for t in accepted["task_ids"])
    assert len(remote["seasons"]) == (2 if renamed else 1)
    assert sum("/season/add" in p for p in remote["calls"]) == len(remote["seasons"])
    assert sorted(aid for members in remote["members"].values() for aid in members) == [123, 124]
    assert len(remote["submissions"]) == 2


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


def test_locked_create_preserves_receipt_without_reservation(
    real_bilibili, bilibili_work, ordinary_api, tmp_path
):
    service, (_, remote, _) = real_bilibili
    database = service.database
    accepted, _, _ = enqueue(bilibili_work, ordinary_api)
    (tid,) = accepted["task_ids"]
    store = ExecutionStore(database)
    store.register()
    Supervisor(store).execute(store.claim())
    receipt = service.task(tid)["receipt"]
    isolation, image = isolate(database, tmp_path, "bilibili")

    class LockedCreate(EngineCollection):
        def __call__(self, action, job, **kwargs):
            if action == "create":
                with lock_engine_image(image):
                    return super().__call__(action, job, **kwargs)
            return super().__call__(action, job, **kwargs)

    CollectionWorker(database, remote=LockedCreate).tick()
    assert isolation.paused() == ("bilibili",)
    worker = CollectionWorker(database)
    worker.tick()
    with database.read() as conn:
        assert not db.many(conn, select(db.collection_creations))
        (job,) = db.many(conn, select(db.collection_jobs))
        assert job["owner"] is None and job["state"] == "pending"
    assert not any(path.split("?")[0].endswith("/season/add") for path in remote["calls"])
    assert service.task(tid)["receipt"] == receipt and receipt
    isolation.probe("bilibili", startup=True)
    worker.tick()
    assert sum(path.split("?")[0].endswith("/season/add") for path in remote["calls"]) == 1
    assert service.task(tid)["collection"]["state"] == "joined"
    assert len(remote["submissions"]) == 1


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
