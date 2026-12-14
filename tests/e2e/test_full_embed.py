"""完整嵌入 `/embed/app/*`、单页兼容 `/embed/*`、iframe 协议与部署绑定端到端测试。"""

from contextlib import ExitStack
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import os
from threading import Thread
from urllib.parse import urlencode
from uuid import uuid4

import pytest

from helpers.browser_e2e import (
    CHROME_SKIP,
    configure_bilibili_login_fixture,
    dashboard_server,
    launch_chrome,
    require_browser_prerequisites,
    wait_until,
)
from test_cli_server_worker import Environment

pytestmark = CHROME_SKIP


@pytest.fixture
def mumu_parent(tmp_path):
    directory = tmp_path / "parent"
    directory.mkdir()
    (directory / "index.html").write_text(
        """<!doctype html><title>MuMu test parent</title>
        <iframe style="width:95vw;height:90vh"></iframe><script>
        const frame = document.querySelector('iframe');
        const src = new URLSearchParams(location.search).get('src');
        const origin = new URL(src).origin;
        window.messages = [];
        onmessage = event => {
          if (event.source === frame.contentWindow && event.origin === origin &&
              event.data?.protocol === 'upload-platform-embed' && event.data.version === 1)
            messages.push(event.data);
        };
        window.send = (type, payload, version = 1) => frame.contentWindow.postMessage(
          {protocol:'upload-platform-embed', version, type, payload}, origin);
        window.mount = nextSrc => {
          window.messages = [];
          frame.src = nextSrc;
        };
        frame.src = src;
        </script>""",
        encoding="utf-8",
    )
    handler = partial(SimpleHTTPRequestHandler, directory=str(directory))
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join()


def test_full_embed(tmp_path, work_factory, mumu_parent):
    playwright = require_browser_prerequisites(
        require_dist=not os.getenv("UPLOAD_PLATFORM_TEST_EMBED_BUNDLE")
    )
    env = Environment(tmp_path)
    fixture = configure_bilibili_login_fixture(tmp_path)
    env.env["UPLOAD_PLATFORM_BILIBILI_CONFIG"] = str(fixture["config"])
    env.env["BUE_FIXTURE_CONTROL"] = str(fixture["control"])
    directory, manifest = work_factory()
    work = manifest["work"]["id"]

    with ExitStack() as stack:
        stack.callback(env.close)
        stack.enter_context(
            dashboard_server(
                env,
                data_dir=tmp_path / "data",
                log_name="bundle.log",
                use_embed_bundle=True,
            )
        )
        wait_until(lambda: env.http.get("/system/health").is_success)
        deployment = env.http.get("/system/health").json()["deployment_id"]
        env.cli("account", "login")
        env.cli("work", "register", "--dir", str(directory))
        task = env.cli("work", "upload", work)["operation_result"]["tasks"][0]["task_id"]

        browser = stack.enter_context(
            launch_chrome(
                playwright,
                args=[f"--host-resolver-rules=MAP 127.0.0.1:8000 127.0.0.1:{mumu_parent}"],
            )
        )
        context = browser.new_context()
        page = context.new_page()
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        expect = playwright.expect
        base = env.url + "/embed/app/"
        binding = "?deployment=" + deployment
        parent = "http://127.0.0.1:8000/?" + urlencode({"src": base + "overview" + binding})
        page.goto(parent)
        page.wait_for_function("messages.some(m => m.type === 'ready')")
        frame = page.frames[1]
        nav = frame.get_by_role("navigation")

        def check(path, title):
            frame.wait_for_url(base + path + binding, wait_until="commit")
            expect(frame.get_by_role("heading", name=title, exact=True)).to_be_visible()
            expect(nav.get_by_role("link")).to_have_count(7)
            assert page.url == parent and page.frames[1] == frame

        def click_detail(kind, identifier):
            link = frame.locator(f'a[href="/embed/app/{kind}/{identifier}{binding}"]').first
            link.click()

        check("overview", "概览")
        click_detail("tasks", task)
        check("tasks/" + task, "任务快照")
        frame.get_by_role("link", name="文件上传平台").click()
        check("overview", "概览")

        upload = nav.get_by_role("link", name="网盘上传", exact=True)
        expect(upload).to_have_attribute("href", "/embed/app/upload" + binding)
        upload.click()
        check("upload", "百度网盘手动上传")
        frame.goto(frame.url)
        check("upload", "百度网盘手动上传")
        expect(frame.get_by_role("button", name="新建草稿")).to_be_visible()

        for path, title in (
            ("accounts", "账号"),
            ("works", "作品"),
            ("tasks", "任务"),
            ("schedules", "定时规则"),
            ("settings", "设置"),
        ):
            nav.get_by_role("link", name=title, exact=True).click()
            check(path, title)
            if path == "accounts":
                frame.get_by_role("button", name="停用", exact=True).click()
                page.wait_for_function(
                    "messages.some(m => m.type === 'account-updated' && m.payload.status === 'disabled')"
                )
            if path == "works":
                click_detail("works", work)
                check("works/" + work, "登记信息")
                frame.goto(frame.url)
                check("works/" + work, "登记信息")
                click_detail("tasks", task)
                check("tasks/" + task, "任务快照")
                click_detail("works", work)
                frame.get_by_role("link", name="← 作品").click()
                check("works", "作品")
            if path == "tasks":
                click_detail("tasks", task)
                frame.get_by_role("link", name="← 任务").click()
                check("tasks", "任务")

        frame.evaluate("history.back()")
        check("schedules", "定时规则")
        frame.evaluate("history.forward()")
        check("settings", "设置")

        # 未知协议版本（version=2）必须被忽略，不触发页面跳转。
        page.evaluate("task => send('open-task', {task_id: task}, 2)", task)
        expect(frame.get_by_role("heading", name="设置", exact=True)).to_be_visible()

        page.evaluate("task => send('open-task', {task_id: task})", task)
        check("tasks/" + task, "任务快照")
        before_reload = page.evaluate("messages.filter(m => m.type === 'ready').length")
        frame.evaluate("location.reload()")
        check("tasks/" + task, "任务快照")
        page.wait_for_function(
            "n => messages.filter(m => m.type === 'ready').length > n", arg=before_reload
        )

        frame.get_by_role("button", name="取消任务").click()
        frame.get_by_role("button", name="确认", exact=True).click()
        page.wait_for_function(
            "id => messages.some(m => m.type === 'task-updated' && m.payload.id === id && m.payload.status === 'CANCELLED')",
            arg=task,
        )

        for query, message in [
            ("", "尚未绑定"),
            ("?deployment=bad", "编号无效"),
            (binding + "&deployment=" + deployment, "编号无效"),
            ("?deployment=" + str(uuid4()), "部署已切换"),
        ]:
            frame.goto(base + "tasks/" + task + query)
            expect(frame.get_by_role("alert")).to_contain_text(message)
            expect(frame.get_by_role("button")).to_have_count(0)

        # 单页兼容入口 `/embed/*` 仍支持账号管理、无导航栏、握手与合法/非法协议版本过滤。
        single_accounts = env.url + "/embed/accounts" + binding
        page.evaluate("src => mount(src)", single_accounts)
        page.wait_for_function("messages.some(m => m.type === 'ready')")
        single_frame = page.frames[1]
        expect(single_frame.get_by_role("heading", name="账号", exact=True)).to_be_visible()
        expect(single_frame.get_by_role("navigation")).to_have_count(0)
        page.evaluate("task => send('open-task', {task_id: task}, 2)", task)
        expect(single_frame.get_by_role("heading", name="账号", exact=True)).to_be_visible()
        page.evaluate("task => send('open-task', {task_id: task})", task)
        single_frame.wait_for_url(env.url + "/embed/tasks/" + task + binding, wait_until="commit")
        expect(single_frame.get_by_role("heading", name="任务快照", exact=True)).to_be_visible()
        expect(single_frame.locator("header .status")).to_have_text("已取消")
        before_reload = page.evaluate("messages.filter(m => m.type === 'ready').length")
        single_frame.evaluate("location.reload()")
        page.wait_for_function(
            "n => messages.filter(m => m.type === 'ready').length > n", arg=before_reload
        )
        expect(single_frame.locator("header .status")).to_have_text("已取消")

        for path, title in (("accounts", "账号"), ("works", "作品"), ("tasks", "任务")):
            single_frame.goto(env.url + "/embed/" + path + binding)
            expect(single_frame.get_by_role("heading", name=title, exact=True)).to_be_visible()
            expect(single_frame.get_by_role("navigation")).to_have_count(0)

        assert not context.cookies()
        assert page.url == parent and not errors


@pytest.mark.parametrize("action", ["仅登记作品", "提交上传任务"], ids=["register", "submit"])
def test_embed_keeps_deployment_after_port_takeover(tmp_path, work_factory, action):
    playwright = require_browser_prerequisites(
        require_dist=not os.getenv("UPLOAD_PLATFORM_TEST_EMBED_BUNDLE")
    )
    directory, _ = work_factory()
    environment = Environment(tmp_path)
    environment.env.pop("UPLOAD_PLATFORM_BILIBILI_CONFIG", None)

    def health(previous=None):
        response = environment.http.get("/system/health")
        if response.is_success:
            value = response.json()["deployment_id"]
            return value if value != previous else None
        return None

    try:
        with launch_chrome(playwright) as browser:
            # 两个标签页分别打开完整嵌入 `/embed/app/works` 与兼容单页 `/embed/works`，同测端口接管防误写。
            app_page = browser.new_page()
            single_page = browser.new_page()
            with dashboard_server(
                environment,
                data_dir=tmp_path / "data",
                log_name="takeover-first.log",
                use_embed_bundle=True,
            ):
                deployment = wait_until(health)
                origin = environment.url
                for unbound in ("/embed/app/accounts", "/embed/accounts"):
                    app_page.goto(origin + unbound)
                    playwright.expect(app_page.get_by_role("alert")).to_contain_text("尚未绑定")

                for tab, path in (
                    (app_page, "/embed/app/works"),
                    (single_page, "/embed/works"),
                ):
                    tab.goto(f"{origin}{path}?deployment={deployment}")
                    tab.get_by_role("button", name="登记本机作品").click()
                    tab.get_by_label("素材根目录").fill(str(directory))
                    tab.get_by_role("button", name="预览配置").click()
                    playwright.expect(tab.get_by_text("合并为多 P 稿件")).to_be_visible()

            with dashboard_server(
                environment,
                data_dir=tmp_path / "other",
                log_name="takeover-second.log",
                use_embed_bundle=True,
            ):
                assert wait_until(lambda: health(deployment)) != deployment
                for tab in (app_page, single_page):
                    tab.get_by_role("button", name=action).click()
                    playwright.expect(tab.get_by_role("alert")).to_contain_text("部署已切换")
                for prefix in ("/embed/app", "/embed"):
                    for name in ("accounts", "tasks", "works"):
                        app_page.goto(f"{origin}{prefix}/{name}?deployment={deployment}")
                        playwright.expect(app_page.get_by_role("alert")).to_contain_text(
                            "部署已切换"
                        )
                        app_page.reload()
                        playwright.expect(app_page.get_by_role("alert")).to_contain_text(
                            "部署已切换"
                        )
                assert environment.http.get("/works").json()["items"] == []
                assert environment.http.get("/tasks").json()["items"] == []
    finally:
        environment.close()
