from contextlib import ExitStack
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import sys
from threading import Thread
from uuid import uuid4

import pytest

from helpers.bilibili_cases import write_json
from test_cli_server_worker import Environment, wait_until
from test_windows_package import launch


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
        window.send = (type, payload) => frame.contentWindow.postMessage(
          {protocol:'upload-platform-embed', version:1, type, payload}, origin);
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


@pytest.mark.skipif(not os.getenv("UPLOAD_PLATFORM_TEST_CHROME"), reason="requires Chrome")
def test_full_embed(tmp_path, work_factory, mumu_parent):
    from urllib.parse import urlencode

    playwright = pytest.importorskip("playwright.sync_api")
    env = Environment(tmp_path)
    build = "core-protocol-v1-fixture"
    caps = tmp_path / "capabilities.json"
    write_json(caps, {"protocol_version": 1, "engine_build_id": build, "submit_api": "web"})
    write_json(
        tmp_path / "engine.json",
        {
            "build_id": build,
            "executable": sys.executable,
            "state_root": str(tmp_path / "private"),
            "capabilities_file": str(caps),
            "allow_test_engine": True,
            "test_arguments": [
                str(Path(__file__).resolve().parents[1] / "helpers/bilibili_fixture.py")
            ],
        },
    )
    write_json(tmp_path / "control.json", {})
    env.env["UPLOAD_PLATFORM_BILIBILI_CONFIG"] = str(tmp_path / "engine.json")
    env.env["BUE_FIXTURE_CONTROL"] = str(tmp_path / "control.json")
    directory, manifest = work_factory()
    work = manifest["work"]["id"]
    with ExitStack() as stack:
        stack.callback(env.close)
        bundle = os.getenv("UPLOAD_PLATFORM_TEST_EMBED_BUNDLE")
        if bundle:
            stack.enter_context(
                launch(Path(bundle), "server", env.env, tmp_path / "bundle.log", tmp_path / "data")
            )
        else:
            env.env["UPLOAD_PLATFORM_DASHBOARD_DIR"] = str(
                Path(__file__).resolve().parents[2] / "web/dist"
            )
            env.start("server")
        wait_until(lambda: env.http.get("/system/health").is_success)
        deployment = env.http.get("/system/health").json()["deployment_id"]
        env.cli("account", "login")
        env.cli("work", "register", "--dir", str(directory))
        task = env.cli("work", "upload", work)["operation_result"]["tasks"][0]["task_id"]
        runner = stack.enter_context(playwright.sync_playwright())
        browser = runner.chromium.launch(
            executable_path=os.environ["UPLOAD_PLATFORM_TEST_CHROME"],
            args=[f"--host-resolver-rules=MAP 127.0.0.1:8000 127.0.0.1:{mumu_parent}"],
        )
        stack.callback(browser.close)
        page = browser.new_page()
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
            expect(nav.get_by_role("link")).to_have_count(6)
            assert page.url == parent and page.frames[1] == frame

        def click_detail(kind, identifier):
            link = frame.locator(f'a[href="/embed/app/{kind}/{identifier}{binding}"]').first
            link.click()

        check("overview", "概览")
        click_detail("tasks", task)
        check("tasks/" + task, "任务快照")
        frame.get_by_role("link", name="文件上传平台").click()
        check("overview", "概览")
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
        page.evaluate("task => send('open-task', {task_id: task})", task)
        check("tasks/" + task, "任务快照")
        frame.evaluate("location.reload()")
        check("tasks/" + task, "任务快照")
        page.wait_for_function("messages.filter(m => m.type === 'ready').length >= 3")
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
        for path, title in (("accounts", "账号"), ("works", "作品"), ("tasks", "任务")):
            frame.goto(env.url + "/embed/" + path + binding)
            expect(frame.get_by_role("heading", name=title, exact=True)).to_be_visible()
            expect(nav).to_have_count(0)
        assert page.url == parent and not errors
