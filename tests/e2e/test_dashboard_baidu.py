"""百度网盘真实 Chrome 浏览器端到端测试：扫码登录 -> 网盘上传选材与目录浏览 -> 私有草稿预览 -> 统一提交 -> 不可变批次详情。"""

import json
import os
from pathlib import Path
import sqlite3
import subprocess
from threading import Event

import httpx
import pytest

from conftest import live_api
from upload_platform.application import drafts, manifest
from helpers.browser_e2e import (
    CHROME_SKIP,
    dashboard_server,
    launch_chrome,
    require_browser_prerequisites,
    wait_until,
)
from test_cli_server_worker import Environment

# 复用 P2 跨仓真实引擎夹具
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "integration"))
from test_baidu_real_engine_p2 import MockBaiduFixture  # noqa: E402
from test_baidu_manual_drafts_and_dashboard_p4 import _baidu_env  # noqa: E402

pytestmark = CHROME_SKIP


def _fixture_exe() -> Path | None:
    raw = os.environ.get("BAIDU_FIXTURE_ENGINE_EXE")
    if not raw:
        return None
    path = Path(raw)
    return path if path.is_file() else None


def test_dashboard_baidu_qr_login_manual_upload_and_batch_detail_in_chrome(tmp_path):
    playwright = require_browser_prerequisites()
    exe = _fixture_exe()
    if exe is None:
        pytest.skip("requires BAIDU_FIXTURE_ENGINE_EXE for real Chrome Baidu E2E")

    fixture = MockBaiduFixture()
    fixture.dirs["/备份"] = {
        "fs_id": 800001,
        "path": "/备份",
        "server_filename": "备份",
        "size": 0,
        "isdir": 1,
    }
    caps_data = json.loads(
        subprocess.check_output([str(exe), "capabilities"], text=True, encoding="utf-8")
    )
    caps_file = tmp_path / "baidu-caps.json"
    caps_file.write_text(json.dumps(caps_data), encoding="utf-8")
    baidu_cfg_file = tmp_path / "baidu-engine.json"
    baidu_cfg_file.write_text(
        json.dumps(
            {
                "executable": str(exe),
                "build_id": caps_data["engine_build_id"],
                "state_root": str(tmp_path / "baidu-private"),
                "capabilities_file": str(caps_file),
                "allow_test_engine": True,
                "test_arguments": ["--fixture-url", fixture.base_url],
            }
        ),
        encoding="utf-8",
    )

    user_folder = tmp_path / "资料" / "项目A"
    (user_folder / "空目录").mkdir(parents=True)
    (user_folder / "说明.txt").write_bytes(b"chrome e2e baidu upload")
    (user_folder / "零字节.txt").write_bytes(b"")

    env = Environment(tmp_path)
    env.env.pop("UPLOAD_PLATFORM_BILIBILI_CONFIG", None)
    env.env["UPLOAD_PLATFORM_BAIDU_CONFIG"] = str(baidu_cfg_file)
    try:
        with launch_chrome(playwright) as browser:
            with dashboard_server(env, data_dir=tmp_path / "core-data"):
                wait_until(lambda: env.http.get("/system/health").is_success)
                context = browser.new_context(viewport={"width": 1360, "height": 900})
                page = context.new_page()
                errors = []
                page.on("pageerror", lambda err: errors.append(str(err)))
                expect = playwright.expect

                # 1. Accounts page: Baidu QR login -> creates account with UID 1516492853, zero secrets in DOM
                page.goto(env.url + "/accounts")
                expect(page.get_by_role("heading", name="账号")).to_be_visible()
                add_baidu = page.get_by_role("button", name="添加 百度网盘 账号")
                expect(add_baidu).to_be_enabled()
                add_baidu.click()
                page.get_by_role("button", name="开始百度扫码").click()
                expect(page.get_by_text("UID 1516492853")).to_be_visible(timeout=25000)
                assert "BDUSS_FIXTURE_V1" not in page.content()
                assert "credential_reference" not in page.content()

                # 2. Navigate to Baidu Manual Upload (/upload) via sidebar
                page.get_by_role("link", name="网盘上传").click()
                expect(page.get_by_role("heading", name="百度网盘手动上传")).to_be_visible()

                # Add local folder path & browse remote directory /备份
                page.get_by_label("本机绝对路径").fill(str(user_folder))
                page.get_by_role("button", name="加入清单").click()
                page.get_by_role("button", name="浏览网盘目录").click()
                expect(page.get_by_role("button", name="📁 备份")).to_be_visible(timeout=15000)
                page.get_by_role("button", name="📁 备份").click()
                expect(page.get_by_text("远端目录：/备份")).to_be_visible(timeout=15000)
                page.get_by_role("button", name="选中当前目录").click()

                # 3. Build private draft & inspect preview tree
                page.get_by_role("button", name="生成私有草稿并预览文件树").click()
                expect(page.get_by_text("/备份/项目A/说明.txt")).to_be_visible(timeout=10000)
                expect(page.get_by_text("/备份/项目A/零字节.txt")).to_be_visible()
                expect(page.get_by_text("/备份/项目A/空目录")).to_be_visible()
                # Verify ZERO upload.yaml pollution in user's original directory!
                assert not (user_folder / "upload.yaml").exists()
                assert not (user_folder.parent / "upload.yaml").exists()

                # 4. Submit unified batch -> navigates to Batch Detail (/batches/{id})
                page.get_by_role("button", name="确认冻结清单并提交上传").click()
                expect(page.get_by_role("heading", name="受理批次详情")).to_be_visible(
                    timeout=15000
                )
                expect(page.get_by_text("/备份/项目A/空目录")).to_be_visible()
                expect(page.get_by_text("/备份/项目A/说明.txt")).to_be_visible()
                batch_id = page.url.split("/")[-1]
                path = "/dashboard/batches/" + batch_id
                response = env.http.get("/batches/" + batch_id)
                response.raise_for_status()
                header = "x-upload-platform-deployment"
                deployment = response.headers[header]
                members = {
                    item["snapshot"]["remote_path"]: item["id"] for item in response.json()["tasks"]
                }
                failed = members["/备份/项目A/说明.txt"]
                success = members["/备份/项目A/零字节.txt"]
                reads = []
                page.on(
                    "request", lambda req: reads.append(req) if req.url.endswith(path) else None
                )
                pattern = "**/api/v1" + path
                refresh = page.get_by_role("button", name="刷新", exact=True)
                alert = page.get_by_role("alert")
                # 首次读取失败也会自动恢复，后续读取卡住时保留已有数据。
                page.route(pattern, lambda route: route.abort(), times=1)
                page.reload()
                expect(alert).to_contain_text("正在自动重试")
                expect(page.get_by_text("/备份/项目A/说明.txt")).to_be_visible(timeout=10000)
                held = []
                page.route(pattern, lambda route: held.append(route), times=1)
                refresh.click()
                expect(alert).to_contain_text("读取进度超时", timeout=22000)
                expect(page.get_by_text("/备份/项目A/说明.txt")).to_be_visible()
                expect(alert).to_have_count(0, timeout=10000)
                assert len(held) == 1 and reads[-1].headers[header] == deployment
                # 手动刷新取消旧请求，只有最后一次读取可更新行与按钮。
                page.route(pattern, lambda route: held.append(route), times=1)
                with page.expect_request(pattern):
                    refresh.click()
                with sqlite3.connect(tmp_path / "core-data/core.sqlite3") as conn:
                    conn.execute("UPDATE directory_operations SET status='SUCCEEDED'")
                    conn.execute(
                        "UPDATE tasks SET status=CASE id WHEN ? THEN 'FAILED' ELSE 'SUCCEEDED' END",
                        (success,),
                    )
                refresh.click()
                row = page.get_by_role("row").filter(has_text="说明.txt")
                retry = page.get_by_role("button", name="定向重提", exact=True)
                expect(
                    page.get_by_role("row")
                    .filter(has_text="零字节.txt")
                    .get_by_role("button", name="定向重提")
                ).to_be_visible()
                with sqlite3.connect(tmp_path / "core-data/core.sqlite3") as conn:
                    conn.execute(
                        "UPDATE tasks SET status=CASE id WHEN ? THEN 'FAILED' ELSE 'SUCCEEDED' END",
                        (failed,),
                    )
                refresh.click()
                expect(row.get_by_role("button", name="定向重提")).to_be_enabled()
                assert len(held) == 2
                (user_folder / "零字节.txt").rename(tmp_path / "已移走.txt")
                original_url = page.url
                with page.expect_response("**/tasks/" + failed + "/resubmit") as submitted:
                    retry.click()
                assert submitted.value.request.headers[header] == deployment
                new_id = submitted.value.json()["batch_id"]
                page.get_by_role("link", name="查看新批次", exact=False).click()
                expect(page.get_by_text(new_id, exact=True)).to_be_visible()
                expect(page.get_by_text("/备份/项目A/说明.txt")).to_be_visible()
                expect(page.get_by_text("/备份/项目A/零字节.txt")).to_have_count(0)
                new = env.http.get("/batches/" + new_id).json()["tasks"]
                old = env.http.get("/batches/" + batch_id).json()["tasks"]
                assert len(new) == 1 and new[0]["previous_task_id"] == failed
                assert new[0]["submission_round"] == 2
                assert {t["account_id"] for t in old} == {new[0]["account_id"]}
                assert {t["id"]: t["status"] for t in old} == {
                    success: "SUCCEEDED",
                    failed: "FAILED",
                }
                # 离开仍在轮询的页面，旧请求不再继续。
                new_pattern = "**/api/v1/dashboard/batches/" + new_id
                page.route(new_pattern, lambda route: held.append(route), times=1)
                with page.expect_request(new_pattern):
                    refresh.click()
                with page.expect_event(
                    "requestfailed", predicate=lambda req: req.url.endswith(new_id)
                ):
                    page.get_by_role("link", name="返回网盘上传").click()
                expect(page.get_by_role("heading", name="百度网盘手动上传")).to_be_visible()
                page.goto(original_url)
                writer = context.new_page()
                writer.route(pattern, lambda route: route.fulfill(status=200, json={}), times=1)
                writer.goto(original_url)
                expect(writer.get_by_role("alert")).to_contain_text("未确认原部署")
                expect(writer.get_by_role("button", name="定向重提")).to_have_count(0)
                writer.goto(original_url)
                for tab in (page, writer):
                    expect(tab.get_by_role("button", name="定向重提")).to_be_enabled()
                editor = context.new_page()
                editor.goto(env.url + "/upload")
                editor.get_by_label("本机绝对路径").fill(str(user_folder))
                editor.get_by_role("button", name="加入清单").click()
                build = editor.get_by_role("button", name="生成私有草稿并预览文件树")
                expect(build).to_be_enabled()
                stopped = len(reads)
            with dashboard_server(env, data_dir=tmp_path / "other"):
                wait_until(
                    lambda: env.http.get("/system/health").json()["deployment_id"] != deployment
                )
                assert len(reads) == stopped
                build.click()
                expect(editor.get_by_role("alert")).to_contain_text("部署已切换")
                assert not list((tmp_path / "other" / "drafts").glob("*/upload.yaml"))
                refresh.click()
                writer.get_by_role("button", name="定向重提").click()
                for tab in (page, writer):
                    expect(tab.get_by_role("alert")).to_contain_text("部署已切换")
                    expect(tab.get_by_role("button", name="定向重提")).to_have_count(0)
                assert env.http.get("/tasks").json()["items"] == []
                assert errors == []
    finally:
        env.close()
        fixture.close()


def test_thousand_files_progress_before_result_in_both_pages(tmp_path, clock, monkeypatch):
    playwright = require_browser_prerequisites()
    expect = playwright.expect
    cfg, _, service, _ = _baidu_env(tmp_path, clock)
    folder = tmp_path / "千文件"
    folder.mkdir()
    for index in range(1000):
        (folder / f"f{index:04}").write_bytes(b"x")

    # Hold the actual file operations, not the HTTP response. A buffered implementation
    # cannot reach the assertions that release these gates.
    scanned, first, second, works = (Event() for _ in range(4))
    check_entry = drafts.is_reparse_point
    read_asset = manifest.asset_info_at
    reads = 0

    def check(path):
        if path.name == "f0100":
            assert scanned.wait(30)
        return check_entry(path)

    def read(*args, **kwargs):
        nonlocal reads
        reads += 1
        gate = {201: first, 601: second, 1501: works}.get(reads)
        if gate:
            assert gate.wait(30)
        return read_asset(*args, **kwargs)

    monkeypatch.setattr(drafts, "is_reparse_point", check)
    monkeypatch.setattr(manifest, "asset_info_at", read)
    with live_api(service) as origin, launch_chrome(playwright) as browser:
        page = browser.new_page()
        page.clock.install()
        page.goto(origin + "/upload")
        page.get_by_label("本机绝对路径").fill(str(folder))
        page.get_by_role("button", name="加入清单").click()
        confirm = page.get_by_role("button", name="确认冻结清单并提交上传")
        stop = page.get_by_role("button", name="停止等待")
        try:
            page.get_by_role("button", name="生成私有草稿并预览文件树").click()
            expect(page.get_by_text("已发现 1000 项，已初检 100 项")).to_be_visible(timeout=15000)
            scanned.set()
            expect(page.get_by_text("已完成 200 / 1000")).to_be_visible(timeout=15000)
            expect(confirm).to_have_count(0)
            assert httpx.get(origin + "/api/v1/system/health", trust_env=False).is_success
            page.clock.fast_forward(12_000)
            first.set()
            expect(page.get_by_text("已完成 600 / 1000")).to_be_visible(timeout=15000)
            page.clock.fast_forward(12_000)
            expect(stop).to_have_count(0)
            page.clock.fast_forward(9_000)
            expect(stop).to_be_visible()
            second.set()
            expect(page.get_by_text("/备份/千文件/f0999", exact=True)).to_be_visible(timeout=30000)
            expect(stop).to_have_count(0)
            expect(confirm).to_be_enabled()
            expect(page.locator("details tbody tr")).to_have_count(1001)
            assert reads == 1000
            (path,) = (cfg.data_dir / "drafts").glob("*/upload.yaml")
            page.goto(origin + "/works")
            page.get_by_role("button", name="登记本机作品").click()
            page.get_by_label("素材根目录").fill(str(tmp_path))
            page.get_by_label("配置路径", exact=False).fill(str(path))
            page.get_by_role("button", name="预览配置").click()
            submit = page.get_by_role("button", name="提交上传任务")
            expect(page.get_by_text("已完成 500 / 1000")).to_be_visible(timeout=20000)
            expect(submit).to_have_count(0)
            works.set()
            expect(submit).to_be_enabled(timeout=25000)
            expect(page.get_by_text("1000 个文件 · 1 个显式目录")).to_be_visible()
            assert reads == 2000
            assert not httpx.get(origin + "/api/v1/tasks", trust_env=False).json()["items"]
        finally:
            for gate in (scanned, first, second, works):
                gate.set()


def test_new_draft_preserves_unaccepted_submission_and_binding(tmp_path, clock):
    playwright = require_browser_prerequisites()
    expect = playwright.expect
    cfg, _, service, _ = _baidu_env(tmp_path, clock)
    source = tmp_path / "原件.txt"
    source.write_bytes(b"x")
    with live_api(service) as origin, launch_chrome(playwright) as browser:
        page = browser.new_page()
        page.goto(origin + "/upload")
        page.get_by_label("本机绝对路径").fill(str(source))
        page.get_by_role("button", name="加入清单").click()
        build = page.get_by_role("button", name="生成私有草稿并预览文件树")
        confirm = page.get_by_role("button", name="确认冻结清单并提交上传")
        deployment = httpx.get(origin + "/api/v1/system/health", trust_env=False).json()[
            "deployment_id"
        ]
        header = "x-upload-platform-deployment"
        pattern = "**/dashboard/baidu-drafts/preview?progress=1"
        attempts = []
        page.on(
            "request", lambda r: attempts.append(r) if "baidu-drafts/preview" in r.url else None
        )
        page.route(
            pattern, lambda r: r.fulfill(status=403, json={"code": "forbidden_source"}), times=1
        )
        build.click()
        expect(confirm).to_be_enabled()
        assert [r.headers[header] for r in attempts] == [deployment, deployment]
        (original,) = (cfg.data_dir / "drafts").glob("*/upload.yaml")
        content = original.read_bytes()
        submit = "**/api/v1/submissions"
        page.route(submit, lambda r: r.abort("connectionreset"), times=1)
        with page.expect_request(submit) as sent:
            confirm.click()
        replay = page.get_by_role("button", name="按原请求重放")
        expect(replay).to_be_enabled()
        expect(confirm).to_have_count(0)
        page.get_by_label("网盘目标父目录").fill("/新目录")
        build.click()
        expect(page.get_by_text("/新目录/原件.txt", exact=True)).to_be_visible()
        assert attempts[-1].post_data_json["draft_id"] is None
        assert original.read_bytes() == content
        assert len(list((cfg.data_dir / "drafts").glob("*/upload.yaml"))) == 2
        with page.expect_response(submit) as accepted:
            replay.click()
        assert accepted.value.status == 201
        request = accepted.value.request
        assert request.headers["idempotency-key"] == sent.value.headers["idempotency-key"]
        assert request.post_data == sent.value.post_data
        expect(replay).to_have_count(0)
        expect(confirm).to_be_enabled()
        expect(page.get_by_text("/新目录/原件.txt", exact=True)).to_be_visible()
        batch = accepted.value.json()["batch_id"]
        data = httpx.get(origin + "/api/v1/batches/" + batch, trust_env=False).json()
        assert data["tasks"][0]["snapshot"]["remote_path"] == "/备份/原件.txt"
