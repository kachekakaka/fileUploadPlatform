"""Windows 成品包与 MuMu 真实客户端联调、任务原片直传与控制台嵌入端到端验收。"""

import asyncio
from concurrent.futures import Future
from contextlib import closing, contextmanager
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import threading
import time
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
import uvicorn
import yaml

from helpers.bilibili_cases import write_json
from helpers.browser_e2e import launch_chrome
from helpers.windows_package import (
    DEPLOYMENT,
    ORIGIN,
    assert_port_free,
    extract_bundle,
    launch,
    package_http_client,
    prepare_fixture_engine_env,
    verify_bundle_metadata,
    wait_until,
)

pytestmark = pytest.mark.skipif(
    not all(
        os.getenv(name)
        for name in (
            "UPLOAD_PLATFORM_TEST_ZIP",
            "UPLOAD_PLATFORM_TEST_MUMU",
            "UPLOAD_PLATFORM_TEST_CHROME",
        )
    ),
    reason="set Windows ZIP, MuMu checkout, and Chrome paths for package verification",
)

MUMU_SAMPLE_STARTED = datetime.fromisoformat("2026-11-20T20:09:00+08:00").timestamp()
MUMU_MANUAL_FIELDS = {
    "title": "测试主播｜2026-11-20 20:09｜直播回放",
    "description": "",
    "tags": ["直播回放", "测试主播"],
    "category_id": 171,
    "copyright": 2,
    "source": "转载",
    "publish_mode": "self_only",
}


class DropAcceptedReply(httpx.AsyncBaseTransport):
    """把请求真实送到解压后的 API，只在提交成功返回 201 后人为丢弃回包。"""

    def __init__(self):
        self.accepted = None

    async def handle_async_request(self, request):
        async with httpx.AsyncHTTPTransport() as transport:
            response = await transport.handle_async_request(request)
            try:
                content = await response.aread()
            finally:
                await response.aclose()
        if request.method == "POST" and request.url.path == "/api/v1/submissions":
            assert response.status_code == 201, content
            self.accepted = json.loads(content)
            raise httpx.ReadError("test dropped an already committed reply", request=request)
        return httpx.Response(response.status_code, headers=response.headers, content=content)


def _table_counts(directory):
    with closing(
        sqlite3.connect((directory / "core.sqlite3").as_uri() + "?mode=ro", uri=True)
    ) as conn:
        return [
            conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in ("upload_works", "tasks", "submission_ledger")
        ]


def _login_and_wait_account(http, client, deployment):
    login = http.post("/account-login-sessions", json={}, headers={"Idempotency-Key": str(uuid4())})
    assert login.status_code == 202, login.text
    account = wait_until(lambda: next(iter(asyncio.run(client.accounts(deployment))), None))
    assert account["remote_user_id"] == "42"
    return account


def test_unpacked_zip_with_real_mumu_client(tmp_path, monkeypatch):
    playwright = pytest.importorskip("playwright.sync_api")
    mumu = Path(os.environ["UPLOAD_PLATFORM_TEST_MUMU"])
    assert_port_free(8765)

    bundle = extract_bundle(os.environ["UPLOAD_PLATFORM_TEST_ZIP"], tmp_path / "干净解压目录")
    meta = verify_bundle_metadata(bundle, mumu_checkout=mumu)
    monkeypatch.syspath_prepend(str(mumu))
    from src.orchestrator.segment_upload_api import Parameters
    from src.orchestrator.upload_manifest import file_snapshot, manifest_for, save_manifest
    from src.orchestrator.upload_platform import BridgeError, UploadPlatform

    output = tmp_path / "合成录像"
    output.mkdir()
    clips = []
    for name in ("job-b", "job-a"):
        video = output / name / "000001.mp4"
        video.parent.mkdir()
        video.write_bytes(f"synthetic clip from {name}".encode())
        clips.append({"file": file_snapshot(str(video), output)})

    simulated = tmp_path / "simulated-platform"
    simulated.mkdir()
    env, cfg_overrides = prepare_fixture_engine_env(
        tmp_path,
        meta["python"],
        control_extra={"archive": str(simulated)},
    )
    data = tmp_path / "core-data"
    fresh = tmp_path / "fresh-data"

    with package_http_client(timeout=3) as http:

        def health():
            response = http.get("/system/health")
            return response.json() if response.is_success else None

        with launch(
            bundle, "worker", env, tmp_path / "worker.log", data, config_overrides=cfg_overrides
        ):
            with launch(
                bundle,
                "server",
                env,
                tmp_path / "first-server.log",
                data,
                config_overrides=cfg_overrides,
            ):
                first = wait_until(health)
                deployment = first["deployment_id"]
                wait_until(lambda: any(item["active"] for item in health()["workers"]))
                with launch_chrome(playwright) as browser:
                    page = browser.new_page()
                    page.goto(ORIGIN)
                    playwright.expect(page.get_by_role("heading", name="概览")).to_be_visible()
                    playwright.expect(page.get_by_text("心跳正常")).to_be_visible()
                    page.screenshot(path=tmp_path / "packaged-dashboard.png")

                client = UploadPlatform()
                account = _login_and_wait_account(http, client, deployment)
                asyncio.run(client.panel("accounts"))

                work_id = str(uuid4())
                manifest = manifest_for(
                    output,
                    work_id,
                    {
                        "clips": clips,
                        "account": account,
                        "parameters": Parameters(
                            title="联调合成稿",
                            tags=["合成测试"],
                            category_id=171,
                            copyright=1,
                            publish_mode="self_only",
                        ).model_dump(),
                    },
                )
                path, revision = save_manifest(output, manifest)
                written = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
                expected_paths = ["job-b/000001.mp4", "job-a/000001.mp4"]
                assert written["work"]["id"] == work_id
                assert [video["path"] for video in written["assets"]["videos"]] == expected_paths
                detached = tmp_path / "独立清单" / "upload.yaml"
                detached.parent.mkdir()
                Path(path).rename(detached)
                path = str(detached)

                preview = asyncio.run(
                    client.preview(deployment, {"manifest_path": path, "asset_root": str(output)})
                )
                assert preview["work_id"] == work_id and preview["config_version"] == revision
                request = {
                    "preview_id": preview["preview_id"],
                    "source": {
                        "application": "mumu",
                        "kind": "integration",
                        "external_reference": "package-check",
                    },
                }
                row = {
                    "deployment": deployment,
                    "request": json.dumps(request),
                    "request_key": str(uuid4()),
                }
                mismatch = http.post(
                    "/submissions",
                    json=request,
                    headers={"Idempotency-Key": row["request_key"], DEPLOYMENT: str(uuid4())},
                )
                assert (mismatch.status_code, mismatch.json()["code"]) == (409, "binding")
                assert _table_counts(data) == [0, 0, 0]

                wire = DropAcceptedReply()
                with pytest.raises(BridgeError) as dropped:
                    asyncio.run(UploadPlatform(transport=wire).submit(row))
                assert dropped.value.code == "platform_offline"
                expected = wire.accepted
                assert expected["work_id"] == work_id and expected["config_version"] == revision
                assert expected["status"] == "accepted" and len(expected["task_ids"]) == 1
                assert _table_counts(data) == [1, 1, 1]
                Path(path).rename(Path(path).with_suffix(".offline"))

            with launch(
                bundle,
                "server",
                env,
                tmp_path / "restarted-server.log",
                data,
                config_overrides=cfg_overrides,
            ):
                assert wait_until(health)["deployment_id"] == deployment
                recovered = asyncio.run(client.result(row))
                assert recovered == expected
                assert asyncio.run(client.submit(row)) == expected
                task_id = recovered["task_ids"][0]

                def succeeded():
                    task = asyncio.run(client.task(deployment, task_id))
                    return task if task["status"] == "SUCCEEDED" else None

                task = wait_until(succeeded)
                assert task["attempt_count"] == 1
                assert task["receipt"]["evidence"]["verified_mid"] == "42"
                assert [
                    entry["relative_path"] for entry in task["snapshot"]["assets"]
                ] == expected_paths
                (submission_file,) = simulated.glob("*.json")
                submission = json.loads(submission_file.read_text(encoding="utf-8"))
                assert [part["path"] for part in submission["parts"]] == expected_paths
                assert submission["aid"] == task["receipt"]["evidence"]["aid"]
                assert _table_counts(data) == [1, 1, 1]

        with launch(
            bundle,
            "server",
            env,
            tmp_path / "new-database.log",
            fresh,
            config_overrides=cfg_overrides,
        ):

            def fresh_health():
                file = fresh / "core.sqlite3"
                if not file.is_file():
                    return None
                try:
                    with closing(sqlite3.connect(file.as_uri() + "?mode=ro", uri=True)) as conn:
                        row = conn.execute("SELECT deployment_id FROM schema_version").fetchone()
                except sqlite3.DatabaseError:
                    return None
                state = health()
                return state if row and state and state["deployment_id"] == row[0] else None

            new = wait_until(fresh_health)["deployment_id"]
            assert new != deployment
            reply = http.get(
                "/submissions/result",
                headers={"Idempotency-Key": row["request_key"], DEPLOYMENT: deployment},
            )
            assert reply.status_code == 409 and reply.headers[DEPLOYMENT] == new
            assert _table_counts(fresh) == [0, 0, 0]

        evidence = {
            "package": Path(os.environ["UPLOAD_PLATFORM_TEST_ZIP"]).name,
            "packaged_version": meta["packaged_version"],
            "declared_mumu_revision": meta["declared_mumu_revision"],
            "mumu_revision": meta["mumu_revision"],
            "received_parts": [part["path"] for part in submission["parts"]],
            "deployment_id": deployment,
            "new_deployment_id": new,
            "recovered": recovered,
            "receipt": task["receipt"]["evidence"],
            "original_db_counts": _table_counts(data),
            "new_db_counts": _table_counts(fresh),
            "mismatch_status": mismatch.status_code,
            "reply_dropped_after_http_status": 201,
            "client_error": dropped.value.code,
        }
        write_json(tmp_path / "package-result.json", evidence)
        print(json.dumps(evidence, ensure_ascii=False))


@contextmanager
def _media_receiver(directory):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"<title>Independent local test page</title>")

        def do_PUT(self):
            task, part = self.path.strip("/").split("/")
            assert task == str(UUID(task)) and part in {"1", "2"}
            assert self.headers["Content-Type"] == "video/mp4"
            body = self.rfile.read(int(self.headers["Content-Length"]))
            assert body
            if task == self.server.retry and not self.server.rejected:
                self.server.rejected.append(task)
                status = 503
            else:
                with (directory / f"{task}-{part}.mp4").open("xb") as output:
                    output.write(body)
                self.server.accepted.append((task, int(part)))
                status = 201
            self.send_response(status)
            self.end_headers()

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.retry = None
        server.accepted, server.rejected = [], []
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield server, f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


@contextmanager
def _serve_mumu_console(app):
    with socket.socket() as listener:
        # 通过真实回环 HTTP 提供控制台，使 Chrome 处于本机网络上下文中。
        listener.bind(("127.0.0.1", 8000))
        listener.listen(128)
        server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]})
        thread.start()
        try:
            wait_until(lambda: server.started)
            yield
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive()


def _verify_mumu_console_and_external_browser(
    playwright, jobs, task_ids, origin, external, deployment
):
    with launch_chrome(playwright) as browser:
        context = browser.new_context()
        page = context.new_page()
        for job, task in zip(jobs, task_ids, strict=True):
            page.goto(f"http://127.0.0.1:8000/segments?job_id={job}")
            toggle = page.locator("button.group-toggle").first
            playwright.expect(toggle).to_be_visible()
            if toggle.get_attribute("aria-expanded") != "true":
                toggle.click()
            page.get_by_role("row").filter(has_text="切片 001").get_by_role(
                "button", name="查看任务", exact=True
            ).click()
            playwright.expect(page).to_have_url(f"http://127.0.0.1:8000/uploads/tasks/{task}")
            frame = page.locator("iframe")
            playwright.expect(frame).to_have_attribute(
                "src", f"{ORIGIN}/embed/app/tasks/{task}?deployment={deployment}"
            )
            embedded = page.frame_locator("iframe")
            header = embedded.locator("header")
            playwright.expect(header.locator(".status")).to_have_text("已成功")
            playwright.expect(header.get_by_text(task, exact=True)).to_be_visible()
            task_link = embedded.get_by_role("navigation").get_by_role(
                "link", name="任务", exact=True
            )
            playwright.expect(task_link).to_be_visible()
            playwright.expect(task_link).to_have_attribute(
                "href", f"/embed/app/tasks?deployment={deployment}"
            )

        page.goto(origin)
        response = page.evaluate(
            """async ({api, paths}) => {
                const headers = {'Content-Type':'application/json'};
                const preview = await fetch(api + '/preview', {
                    method:'POST', credentials:'omit', headers, body:JSON.stringify(paths)
                });
                const staged = await preview.json();
                const post = await fetch(api, {
                    method:'POST', credentials:'omit',
                    body:JSON.stringify({preview_id:staged.preview_id}),
                    headers:{...headers, 'Idempotency-Key':crypto.randomUUID()}
                });
                return {preview:preview.status, status:post.status, receipt:await post.json()};
            }""",
            {"api": ORIGIN + "/api/v1/submissions", "paths": external},
        )
        assert (response["preview"], response["status"]) == (200, 201), response
        return response["receipt"]["task_ids"][0]


def _latest_session(ledger, target_id):
    return ledger.row(
        "SELECT * FROM recording_sessions WHERE target_id=? ORDER BY started_at DESC LIMIT 1",
        (target_id,),
    )


def _record_sample_via_scheduler(ledger, target_id, root, room_id, colors, paint):
    """仅通过 MuMu 生产 Scheduler 调度、归档与标题查询生成录制样本，不跨仓导入测试模块或裸 SQL 改表。"""
    from src.mvp.room_resolver import ResolvedRoom, RoomStatus
    from src.orchestrator.models import InstanceSlot, InstanceStatus
    from src.orchestrator.room_query_process import QueryResult
    from src.orchestrator.scheduler import Scheduler

    observed = ResolvedRoom(
        web_rid=f"fixture-{room_id}",
        status=RoomStatus.LIVE,
        room_id=room_id,
        title=f"开录标题-{room_id}",
        nickname="测试主播",
        anchor_uid="9001",
    )
    now = MUMU_SAMPLE_STARTED

    class FakePool:
        def refresh(self):
            return [InstanceSlot(0, "slot-0", InstanceStatus.IDLE)]

    class ImmediateQueries:
        fatal_error = None

        def available(self, _source):
            return True

        def submit(self, _source, _raw):
            future = Future()
            future.set_result(QueryResult(observed))
            return future

        def close(self):
            return None

    recorded_job = {}

    class SyntheticWorkerHandle:
        def __init__(self, spec, on_event=None):
            self.spec = spec
            self.on_event = on_event
            self.proc = SimpleNamespace(pid=os.getpid())
            self.command = ["synthetic-worker", spec.job_id]
            self.created_at = now
            self.forced_stop = False
            self.events_complete = True
            self.delivery_closed = True
            self.event_errors = []
            self._alive = False
            self._seq = 0
            self._run_id = f"run_1_{spec.job_id}"

        def _emit(self, kind, stamp, **fields):
            self._seq += 1
            self.on_event(
                {
                    "event": kind,
                    "job_id": self.spec.job_id,
                    "run_id": self._run_id,
                    "event_seq": self._seq,
                    "event_id": f"{self.spec.job_id}:{self._seq}",
                    "timestamp": stamp,
                    **fields,
                }
            )

        def start(self):
            recorded_job["id"] = self.spec.job_id
            self._alive = True
            self._emit("worker_started", now, pid=self.proc.pid, vmindex=self.spec.vmindex)
            self._emit("instance_lock", now, vmindex=self.spec.vmindex, result="acquired")
            capture_dir = self.spec.output_dir / self._run_id / f"capture_{1:032x}"
            capture_dir.mkdir(parents=True)
            write_json(
                capture_dir / "capture.json",
                {
                    "job_id": self.spec.job_id,
                    "run_id": self._run_id,
                    "room_id": self.spec.target,
                    "anchor_uid": self.spec.expected_anchor_uid,
                    "directory": str(capture_dir),
                    "pattern": "part_%06d.mp4",
                    "start_index": 1,
                    "generation": 1,
                    "registered_at": now - 1,
                },
            )
            (capture_dir / "capture.verified").write_text(str(now), encoding="ascii")
            for index, color in enumerate(colors, 1):
                clip = capture_dir / f"part_{index:06d}.mp4"
                at = now + 2 * (index - 1)
                self._emit(
                    "segment_started",
                    at,
                    segment_index=index,
                    file_path=str(clip),
                    room_identity_status="verified",
                )
                paint(clip, color)
                self._emit(
                    "segment_finished",
                    at + 2,
                    segment_index=index,
                    file_path=str(clip),
                    room_identity_status="verified",
                    duration_sec=2,
                    is_final=(index == len(colors)),
                )

        def is_alive(self):
            return self._alive

        def poll_exit_code(self):
            return 0

        def wait(self, _timeout=10.0):
            return 0

        def stop(self, _timeout=60.0):
            if self._alive:
                self._emit("worker_stopped", now + 2 * len(colors) + 1, exit_code=0)
                self._alive = False
            return 0

    scheduler = Scheduler(
        ledger,
        root,
        instance_indices=[0],
        pool=FakePool(),
        query_executor=ImmediateQueries(),
        handle_factory=SyntheticWorkerHandle,
        clock=lambda: now,
        process_probe=lambda _job: "absent",
        auto_scan=False,
    )
    try:
        meta = ledger.begin_observation(target_id, now)
        ledger.apply_observation(meta, observed)

        stop_requested = False
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            scheduler.tick()
            session = _latest_session(ledger, target_id)
            job_id = recorded_job.get("id")
            if job_id and session and session["title_step"] == "done" and not stop_requested:
                ledger.request_stop(job_id, "manual_stop")
                stop_requested = True
            if (
                stop_requested
                and session
                and session["recording_directory"]
                and session["status"] in ("checking", "only_record")
                and ledger.active_job(target_id) is None
            ):
                return job_id, session
            time.sleep(0.05)
        raise AssertionError(
            f"MuMu 生产调度未在时限内完成样本归档：job={recorded_job}, session={_latest_session(ledger, target_id)}"
        )
    finally:
        scheduler.close()


@pytest.mark.skipif(
    not os.getenv("UPLOAD_PLATFORM_TEST_FFMPEG"),
    reason="supply FFmpeg path for media transfer and MuMu console verification",
)
def test_task_files_reach_receiver_and_mumu_reads_original_slices(
    tmp_path, monkeypatch, work_factory
):
    playwright = pytest.importorskip("playwright.sync_api")
    assert_port_free(8765)
    assert_port_free(8000)

    checkout = Path(os.environ["UPLOAD_PLATFORM_TEST_MUMU"])
    bundle = extract_bundle(os.environ["UPLOAD_PLATFORM_TEST_ZIP"], tmp_path / "解压")
    meta = verify_bundle_metadata(bundle, mumu_checkout=checkout)
    monkeypatch.syspath_prepend(str(checkout))

    from src.orchestrator.segment_uploads import SegmentUploads
    from src.orchestrator.server import Runtime, ServerConfig, create_app
    from src.orchestrator.session_deliveries import SessionDeliveries
    from src.orchestrator.storage import Store
    from src.orchestrator.upload_platform import UploadPlatform

    ffmpeg = os.environ["UPLOAD_PLATFORM_TEST_FFMPEG"]

    def paint(path, color):
        subprocess.run(
            [
                ffmpeg,
                "-nostdin",
                "-v",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                f"color=c={color}:s=64x64:r=10:d=2",
                "-c:v",
                "mpeg4",
                str(path),
            ],
            check=True,
            timeout=15,
        )

    def decodes(path):
        return (
            subprocess.run(
                [
                    ffmpeg,
                    "-nostdin",
                    "-v",
                    "error",
                    "-xerror",
                    "-i",
                    str(path),
                    "-f",
                    "null",
                    os.devnull,
                ],
                timeout=15,
            ).returncode
            == 0
        )

    data = tmp_path / "core"
    console_dir = tmp_path / "mumu"
    first_root, second_root = tmp_path / "手动素材", tmp_path / "自动素材"
    console_dist = Path(
        os.environ.get("UPLOAD_PLATFORM_TEST_MUMU_WEB", str(checkout / "web" / "dist"))
    )
    assert (console_dist / "index.html").is_file(), f"build the MuMu console in {console_dist}"

    console_config = ServerConfig(console_dir, first_root, static_root=console_dist)
    runtime = Runtime(console_config)
    runtime.start = lambda: None
    runtime.close = lambda: None
    runtime.state = "running"
    ledger = runtime.store = Store(console_dir / "orchestrator.sqlite3")

    core = UploadPlatform()
    downloads = tmp_path / "接收端"
    downloads.mkdir()
    try:
        with _media_receiver(downloads) as (sink, origin), package_http_client(timeout=5) as http:
            env, cfg_overrides = prepare_fixture_engine_env(
                tmp_path,
                meta["python"],
                control_extra={"media_receiver": origin},
            )

            def task(task_id):
                reply = http.get(f"/tasks/{task_id}")
                reply.raise_for_status()
                return reply.json()

            with launch(
                bundle,
                "server",
                env,
                tmp_path / "first-api.log",
                data,
                config_overrides=cfg_overrides,
            ):
                deployment = wait_until(lambda: http.get("/system/health").json())["deployment_id"]
                write_json(console_dir / "settings.json", {"upload_deployment": deployment})
                account = _login_and_wait_account(http, core, deployment)

                manual = SegmentUploads(runtime, core, first_root)
                manual_target = ledger.add_target("fixture-manual")
                first_job, manual_session = _record_sample_via_scheduler(
                    ledger, manual_target, first_root, "1200", ("red",), paint
                )
                draft = asyncio.run(
                    manual.preview(first_job, 1, deployment, account, MUMU_MANUAL_FIELDS)
                )
                first = asyncio.run(manual.confirm(draft["ticket"], True))["task_id"]

                automatic = SegmentUploads(runtime, core, second_root)
                automatic_target = ledger.add_target("fixture-auto")
                ledger.save_posting_settings(
                    automatic_target,
                    True,
                    {"deployment": deployment, "category_id": 171, "account": account},
                )
                second_job, auto_session = _record_sample_via_scheduler(
                    ledger, automatic_target, second_root, "1201", ("blue", "lime"), paint
                )
                session_deliveries = SessionDeliveries(
                    runtime,
                    automatic,
                    verify_media=lambda path: SimpleNamespace(
                        is_valid=decodes(path), reject_reason="decode failed"
                    ),
                )
                for _ in range(2):
                    asyncio.run(
                        session_deliveries.deliver(_latest_session(ledger, automatic_target))
                    )
                (arrangement,) = automatic.store.for_segments([(second_job, 1)])
                second = arrangement["task_id"]
                assert first and second and first != second
                assert [task(value)["status"] for value in (first, second)] == ["QUEUED", "QUEUED"]
                manual_path, automatic_path = (
                    Path(task(value)["snapshot"]["manifest_path"]) for value in (first, second)
                )
                assert (
                    manual_path
                    == Path(manual_session["recording_directory"]) / "投稿/001/upload.yaml"
                )
                assert automatic_path == Path(auto_session["recording_directory"]) / "upload.yaml"
                assert sink.accepted == []
                sink.retry = second
                for path in (task(value)["snapshot"]["manifest_path"] for value in (first, second)):
                    file = Path(path)
                    file.rename(file.with_suffix(".offline"))

            with (
                launch(
                    bundle,
                    "server",
                    env,
                    tmp_path / "restarted-api.log",
                    data,
                    config_overrides=cfg_overrides,
                ),
                launch(
                    bundle,
                    "worker",
                    env,
                    tmp_path / "worker.log",
                    data,
                    config_overrides=cfg_overrides,
                ),
            ):
                assert (
                    wait_until(lambda: http.get("/system/health").json())["deployment_id"]
                    == deployment
                )
                assert wait_until(lambda: task(first)["status"] == "SUCCEEDED", timeout=55)
                wait_until(lambda: task(second)["status"] == "RETRY_WAIT", timeout=30)
                assert task(second)["attempt"]["result"]["submission_state"] == "not_submitted"
                assert wait_until(lambda: task(second)["status"] == "SUCCEEDED", timeout=65)
                assert [task(value)["attempt_count"] for value in (first, second)] == [1, 2]
                assert sink.accepted == [
                    (first, 1),
                    (second, 1),
                    (second, 2),
                ] and sink.rejected == [second]
                for task_id, part, index in ((first, 1, 0), (second, 1, 2), (second, 2, 1)):
                    file = downloads / f"{task_id}-{part}.mp4"
                    assert decodes(file)
                    pixel = subprocess.check_output(
                        [
                            ffmpeg,
                            "-nostdin",
                            "-v",
                            "error",
                            "-i",
                            str(file),
                            "-frames:v",
                            "1",
                            "-vf",
                            "scale=1:1,format=rgb24",
                            "-f",
                            "rawvideo",
                            "pipe:1",
                        ],
                        timeout=12,
                    )
                    assert (
                        len(pixel) == 3
                        and pixel[index] > 220
                        and all(component < 35 for i, component in enumerate(pixel) if i != index)
                    )
                external, _ = work_factory()
                with _serve_mumu_console(create_app(console_config, runtime, platform=core)):
                    browser_task = _verify_mumu_console_and_external_browser(
                        playwright,
                        (first_job, second_job),
                        (first, second),
                        origin,
                        {
                            "manifest_path": str(external / "upload.yaml"),
                            "asset_root": str(external),
                        },
                        deployment,
                    )
                assert browser_task not in (first, second)
                wait_until(lambda: task(browser_task)["status"] == "SUCCEEDED")
                results = {
                    "deployment_id": deployment,
                    "manual_task": first,
                    "automatic_task": second,
                    "independent_browser_task": browser_task,
                    "receiver_colors": ["red", "blue", "lime"],
                    "receiver_attempts": [1, 2],
                    "mumu_opened_original_tasks": [first, second],
                }
                write_json(tmp_path / "task-files-result.json", results)
                print(json.dumps(results, ensure_ascii=False))
    finally:
        ledger.close()
