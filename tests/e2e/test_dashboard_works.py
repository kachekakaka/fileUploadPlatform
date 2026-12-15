"""Dashboard 作品草稿登记、丢回执恢复与跨工作区部署隔离端到端测试。"""

from contextlib import ExitStack, contextmanager
import json
import os
from threading import Event
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest

from conftest import live_api, save_manifest
from helpers.browser_e2e import (
    CHROME_SKIP,
    dashboard_server,
    launch_chrome,
    require_browser_prerequisites,
    wait_until,
)
from test_cli_server_worker import Environment

pytestmark = CHROME_SKIP


def test_cancel_or_replace_preview_and_handle_incomplete_or_legacy_response(
    service, work_factory, monkeypatch
):
    playwright = require_browser_prerequisites()
    expect = playwright.expect
    slow, _ = work_factory()
    other, data = work_factory()
    data["work"]["title"] = "改选后的作品"
    save_manifest(other, data)
    prepare = service.prepare_work
    ended, release = Event(), Event()

    def hold_preview(directory, *args, **kwargs):
        if os.path.samefile(directory, slow):
            try:
                while not release.wait(0.05):
                    kwargs["progress"]("files", done=1, total=4)
            finally:
                ended.set()
        return prepare(directory, *args, **kwargs)

    monkeypatch.setattr(service, "prepare_work", hold_preview)
    with live_api(service) as origin, launch_chrome(playwright) as browser:
        page = browser.new_page()
        page.clock.install()
        page.goto(origin + "/works")
        page.get_by_role("button", name="登记本机作品").click()
        directory = page.get_by_label("素材根目录")
        directory.fill(str(slow))
        preview = page.get_by_role("button", name="预览配置")
        submit = page.get_by_role("button", name="提交上传任务")
        try:
            preview.click()
            expect(page.get_by_text("已完成 1 / 4")).to_be_visible()
            page.clock.fast_forward(21_000)
            page.get_by_role("button", name="停止等待").click()
            expect(directory).to_have_value(str(slow))
            assert ended.wait(5), "stopped preview still running"
            ended.clear()
            preview.click()
            expect(page.get_by_text("已完成 1 / 4")).to_be_visible()
            directory.fill(str(other))
            expect(preview).to_be_enabled()
            assert ended.wait(5), "replaced preview still running"
        finally:
            release.set()
        path = "/api/v1/dashboard/works/preview"
        pattern = "**" + path + "?progress=1"
        deployment = page.request.get(origin + "/api/v1/system/health").json()["deployment_id"]
        page.route(
            pattern,
            lambda route: route.fulfill(
                content_type="application/x-ndjson",
                headers={"X-Upload-Platform-Deployment": deployment},
                body='{"type":"progress","phase":"files","done":4,"total":4}\n',
            ),
            times=1,
        )
        preview.click()
        expect(page.get_by_role("alert")).to_contain_text("预览连接中断")
        expect(submit).to_have_count(0)
        # A previous server ignores the query and returns its usual JSON on this same POST.
        page.route(pattern, lambda route: route.continue_(url=origin + path), times=1)
        preview.click()
        expect(page.get_by_role("heading", name="改选后的作品")).to_be_visible()
        expect(submit).to_be_enabled()
        expect(page.get_by_role("alert")).to_have_count(0)


def test_works_registers_a_draft_then_submits_after_enabling_a_target(tmp_path, work_factory):
    playwright = require_browser_prerequisites()
    directory, manifest = work_factory()
    work_id = manifest["work"]["id"]
    target = manifest["upload_units"][0]["targets"][0]
    target["enabled"] = False
    save_manifest(directory, manifest)
    env = Environment(tmp_path)
    env.env.pop("UPLOAD_PLATFORM_BILIBILI_CONFIG", None)

    with ExitStack() as stack:
        stack.callback(env.close)
        stack.enter_context(dashboard_server(env, data_dir=tmp_path / "data"))
        deployment = wait_until(lambda: env.http.get("/system/health").json()["deployment_id"])
        browser = stack.enter_context(launch_chrome(playwright))
        page = browser.new_page()
        expect = playwright.expect
        preview = page.get_by_role("button", name="预览配置")
        register = page.get_by_role("button", name="仅登记作品")
        submit = page.get_by_role("button", name="提交上传任务")

        def open_form():
            page.goto(env.url + "/works")
            page.get_by_role("button", name="登记本机作品").click()
            page.get_by_label("素材根目录").fill(str(directory))

        def is_preview(reply):
            return urlsplit(reply.url).path == "/api/v1/dashboard/works/preview"

        open_form()
        with page.expect_response(is_preview) as preview_reply:
            preview.click()
        assert preview_reply.value.status == 200, preview_reply.value.text()
        assert parse_qs(urlsplit(preview_reply.value.url).query) == {"progress": ["1"]}
        assert preview_reply.value.request.headers["x-upload-platform-deployment"] == deployment
        expect(page.get_by_text("可先登记作品。", exact=False)).to_be_visible()
        expect(register).to_be_enabled()
        expect(submit).to_be_disabled()
        assert env.http.get("/works").json()["items"] == []

        with page.expect_response(lambda reply: reply.url.endswith("/dashboard/works")) as saved:
            register.click()
        assert saved.value.status == 201
        assert saved.value.request.headers["x-upload-platform-deployment"] == deployment
        page.get_by_role("link", name="查看作品", exact=True).click()
        expect(page.get_by_role("heading", name="登记信息")).to_be_visible()
        assert page.url.endswith("/works/" + work_id)
        assert [row["id"] for row in env.http.get("/works").json()["items"]] == [work_id]
        assert env.http.get("/tasks").json()["items"] == []
        pending_keys = page.evaluate(
            "Object.keys(localStorage).filter(key => key.startsWith('upload-platform.submission.v1.'))"
        )
        assert pending_keys == []

        target["enabled"] = True
        save_manifest(directory, manifest)
        (account,) = env.http.get("/accounts").json()["items"]

        def set_account_enabled(enabled):
            changed = env.http.patch(
                "/accounts/" + account["id"],
                json={"enabled": enabled},
                headers={"Idempotency-Key": str(uuid4())},
            )
            assert changed.status_code == 200 and changed.json()["enabled"] is enabled
            assert "status" not in changed.json()

        set_account_enabled(False)
        open_form()
        with page.expect_response(is_preview) as disabled:
            preview.click()
        assert disabled.value.status == 200
        error = json.loads(disabled.value.text().splitlines()[-1])
        assert (error["type"], error["status"], error["error"]["code"]) == (
            "error",
            409,
            "invalid_account",
        )
        expect(page.get_by_role("alert")).to_contain_text("目标账号已手动停用")
        expect(submit).to_have_count(0)
        assert env.http.get("/tasks").json()["items"] == []

        set_account_enabled(True)
        preview.click()
        expect(submit).to_be_enabled()
        # 预览后停用导致首次受理被明确拒绝。保留表单，不能留下一个待查单。
        set_account_enabled(False)
        submit.click()
        expect(page.get_by_role("alert")).to_contain_text("目标账号已手动停用")
        expect(page.get_by_role("button", name="查回原请求")).to_have_count(0)
        expect(page.get_by_label("素材根目录")).to_have_value(str(directory))
        set_account_enabled(True)
        submit.click()
        expect(page.get_by_text("已受理 1 个任务")).to_be_visible()
        (task,) = env.http.get("/tasks").json()["items"]
        assert task["work_id"] == work_id


def test_works_independent_pending_submissions_and_directory_receipt(tmp_path, clock, work_factory):
    from test_dashboard_baidu import _baidu_env

    playwright = require_browser_prerequisites()
    expect = playwright.expect
    _, _, service, account = _baidu_env(tmp_path, clock)
    first, manifest = work_factory()
    second = tmp_path / "目录作品"
    (second / "空目录").mkdir(parents=True)
    second_id = str(uuid4())
    save_manifest(
        second,
        {
            "version": 2,
            "work": {"id": second_id, "ready": True, "title": "目录作品"},
            "assets": {"files": []},
            "upload_units": [
                {
                    "id": "dirs",
                    "mode": "file_set",
                    "files": [],
                    "directories": [{"id": "empty", "relative_path": "空目录"}],
                    "targets": [
                        {
                            "platform": "baidu",
                            "account": account,
                            "options": {"remote_directory": "/", "conflict_policy": "fail"},
                        }
                    ],
                }
            ],
        },
    )
    with live_api(service) as origin, launch_chrome(playwright) as browser:
        page = browser.new_page()
        sent, accepted = [], []

        def drop_two(route):
            request = route.request
            sent.append((request.headers["idempotency-key"], request.post_data))
            if len(sent) > 2:
                route.continue_()
                return
            response = route.fetch()
            assert response.status == 201, response.text()
            accepted.append(response.json())
            route.abort("connectionreset")

        page.route("**/api/v1/submissions", drop_two)
        page.goto(origin + "/works")
        page.get_by_role("button", name="登记本机作品").click()
        directory = page.get_by_label("素材根目录")
        prepare = page.get_by_role("button", name="预览配置")
        submit = page.get_by_role("button", name="提交上传任务")
        lookup = page.get_by_role("button", name="查回原请求")
        directory.fill(str(first))
        prepare.click()
        submit.click()
        expect(lookup).to_have_count(1)
        expect(page.get_by_role("button", name="选择素材根目录")).to_be_enabled()
        directory.fill(str(second))
        prepare.click()
        page.get_by_role("button", name="仅登记作品").click()
        expect(page.get_by_role("link", name="查看作品", exact=True)).to_be_visible()
        submit.click()
        expect(lookup).to_have_count(2)
        assert [item["work_id"] for item in accepted] == [manifest["work"]["id"], second_id]
        assert sent[0][0] != sent[1][0]
        page.reload()
        expect(lookup).to_have_count(2)
        directory.fill(str(second))
        prepare.click()
        expect(page.get_by_text("该作品已有待核对的请求", exact=False)).to_be_visible()
        first_row = page.get_by_role("region", name="作品 " + manifest["work"]["id"][:8])
        first_row.get_by_role("button", name="查回原请求").click()
        expect(first_row.get_by_role("link", name="查看任务")).to_have_attribute(
            "href", "/tasks/" + accepted[0]["task_ids"][0]
        )
        expect(lookup).to_have_count(1)
        expect(directory).to_have_value(str(second))
        expect(page.get_by_role("heading", name="目录作品")).to_be_visible()
        page.get_by_role("button", name="重试原请求").click()
        expect(page.get_by_text("已受理 0 个文件任务、1 个目录操作")).to_be_visible()
        expect(page.get_by_role("link", name="查看批次")).to_have_attribute(
            "href", "/batches/" + accepted[1]["batch_id"]
        )
        expect(lookup).to_have_count(0)
        assert len(sent) == 3 and sent[2] == sent[1]
        assert len(page.request.get(origin + "/api/v1/tasks").json()["items"]) == 1
        batches = page.request.get(origin + "/api/v1/batches").json()["items"]
        assert len(batches) == 1 and batches[0]["directory_count"] == 1


def test_works_recovers_dropped_receipt_after_reload_and_navigation(tmp_path, work_factory):
    playwright = require_browser_prerequisites()
    environment = Environment(tmp_path)
    environment.env.pop("UPLOAD_PLATFORM_BILIBILI_CONFIG", None)
    fixtures = [work_factory()[0] for _ in range(2)]

    try:
        with dashboard_server(environment, data_dir=tmp_path / "data"):
            wait_until(lambda: environment.http.get("/system/health").is_success)
            with launch_chrome(playwright) as browser:
                context = browser.new_context()
                page = context.new_page()
                expect = playwright.expect
                for index, directory in enumerate(fixtures):
                    sent, accepted = [], []

                    def intercept(route):
                        request = route.request
                        key = request.headers["idempotency-key"]
                        sent.append(
                            (
                                key,
                                request.post_data,
                                request.headers["x-upload-platform-deployment"],
                            )
                        )
                        if len(sent) > 1:
                            route.continue_()
                            return
                        persisted = page.evaluate(
                            "key => JSON.parse(localStorage.getItem('upload-platform.submission.v1.' + key))",
                            key,
                        )
                        assert persisted["body"] == request.post_data
                        assert persisted["deployment"] == sent[-1][2]
                        response = route.fetch()
                        assert response.status == 201
                        accepted.append(response.json())
                        route.abort("connectionreset")

                    page.goto(environment.url + "/works")
                    page.route("**/api/v1/submissions", intercept)
                    page.get_by_role("button", name="登记本机作品").click()
                    page.get_by_label("素材根目录").fill(str(directory))
                    page.get_by_role("button", name="预览配置").click()
                    page.get_by_role("button", name="提交上传任务").click()
                    expect(page.get_by_role("button", name="查回原请求")).to_be_visible()
                    assert len(accepted) == 1
                    task_id = accepted[0]["task_ids"][0]

                    if index == 0:
                        page.reload()
                        expect(page.get_by_role("button", name="查回原请求")).to_be_visible()
                        page.get_by_role("button", name="查回原请求").click()
                        assert len(sent) == 1
                    else:
                        page.get_by_role("link", name="概览", exact=True).click()
                        expect(page.get_by_role("heading", name="概览", exact=True)).to_be_visible()
                        page.get_by_role("link", name="作品", exact=True).click()
                        expect(page.get_by_role("button", name="重试原请求")).to_be_visible()
                        page.get_by_role("button", name="重试原请求").click()

                    link = page.get_by_role("link", name="查看任务", exact=False)
                    expect(link).to_have_attribute("href", "/tasks/" + task_id)
                    if index == 1:
                        assert len(sent) == 2 and sent[0] == sent[1]
                    assert len(environment.http.get("/tasks").json()["items"]) == index + 1
                    page.unroute("**/api/v1/submissions", intercept)
    finally:
        environment.close()


@pytest.mark.parametrize("entry", ["/works", "/embed/app/works"], ids=["standalone", "embedded"])
def test_works_restores_only_current_deployment(tmp_path, work_factory, entry):
    playwright = require_browser_prerequisites(
        require_dist=not os.getenv("UPLOAD_PLATFORM_TEST_EMBED_BUNDLE")
    )
    expect = playwright.expect
    env = Environment(tmp_path)
    env.env.pop("UPLOAD_PLATFORM_BILIBILI_CONFIG", None)
    directory_a, manifest_a = work_factory()
    directory_b, manifest_b = work_factory()

    @contextmanager
    def workspace(name):
        with dashboard_server(
            env,
            data_dir=tmp_path / name,
            log_name=f"{name}-{uuid4().hex[:8]}.log",
            use_embed_bundle=True,
        ):
            deployment = wait_until(lambda: env.http.get("/system/health").json()["deployment_id"])
            query = "?deployment=" + deployment if entry.startswith("/embed/") else ""
            yield env.url + entry + query

    with ExitStack() as stack:
        stack.callback(env.close)
        browser = stack.enter_context(launch_chrome(playwright))
        page = browser.new_page()
        lookup = page.get_by_role("button", name="查回原请求")
        directory = page.get_by_label("素材根目录")

        def submit(path):
            directory.fill(str(path))
            page.get_by_role("button", name="预览配置").click()
            page.get_by_role("button", name="提交上传任务").click()

        def drop_receipt(route):
            response = route.fetch()
            assert response.status == 201
            route.abort("connectionreset")

        with workspace("a") as address:
            page.goto(address)
            page.get_by_role("button", name="登记本机作品").click()
            page.route("**/api/v1/submissions", drop_receipt, times=1)
            submit(directory_a)
            expect(lookup).to_be_visible()
            (original,) = env.http.get("/tasks").json()["items"]
            assert original["work_id"] == manifest_a["work"]["id"]

        with workspace("b") as address:
            page.goto(address)
            expect(page.get_by_text("还没有登记作品")).to_be_visible()
            expect(lookup).to_have_count(0)
            page.get_by_role("button", name="登记本机作品").click()
            # 未确认部署的业务错误不能清掉第二笔原单。
            page.route(
                "**/api/v1/submissions",
                lambda route: route.fulfill(
                    status=409, json={"code": "preview_expired", "message": "预览已过期"}
                ),
                times=1,
            )
            submit(directory_b)
            expect(lookup).to_be_visible()
            page.reload()
            expect(page.get_by_text("待核对作品 " + manifest_b["work"]["id"][:8])).to_be_visible()
            page.get_by_role("button", name="结束本次操作").click()
            expect(directory).to_be_enabled()
            submit(directory_b)
            expect(page.get_by_text("已受理 1 个任务")).to_be_visible()
            expect(lookup).to_have_count(0)
            (other,) = env.http.get("/tasks").json()["items"]
            assert other["work_id"] == manifest_b["work"]["id"]

        with workspace("a") as address:
            if entry == "/works":
                page.route("**/api/v1/system/health", lambda route: route.abort(), times=1)
                page.goto(address)
                expect(page.get_by_role("alert")).to_contain_text("请刷新作品页")
                expect(lookup).to_have_count(0)
            page.goto(address)
            expect(page.get_by_text("待核对作品 " + manifest_a["work"]["id"][:8])).to_be_visible()
            lookup.click()
            expect(page.get_by_role("link", name="查看任务")).to_have_attribute(
                "href", address.replace("/works", "/tasks/" + original["id"]).removeprefix(env.url)
            )
            expect(lookup).to_have_count(0)
            (recovered,) = env.http.get("/tasks").json()["items"]
            assert recovered["id"] == original["id"]
