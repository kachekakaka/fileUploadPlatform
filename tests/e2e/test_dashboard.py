"""独立 Dashboard 核心浏览/调度流程与外部跨源网页统一提交端到端测试。"""

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from helpers.browser_e2e import (
    CHROME_SKIP,
    dashboard_server,
    launch_chrome,
    require_browser_prerequisites,
    wait_until,
)
from test_cli_server_worker import Environment

pytestmark = CHROME_SKIP


@contextmanager
def _external_origin_page():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"<!doctype html><title>Independent caller</title>")

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


def test_dashboard_core_workflow(tmp_path, work_factory):
    playwright = require_browser_prerequisites()
    directory, _ = work_factory()
    environment = Environment(tmp_path)
    environment.env.pop("UPLOAD_PLATFORM_BILIBILI_CONFIG", None)

    try:
        with dashboard_server(environment, data_dir=tmp_path / "data"):
            wait_until(lambda: environment.http.get("/system/health").is_success)
            origin = environment.url
            with launch_chrome(playwright) as browser:
                context = browser.new_context(viewport={"width": 1320, "height": 900})
                page = context.new_page()
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                expect = playwright.expect

                page.goto(origin)
                expect(page.get_by_role("heading", name="概览")).to_be_visible()
                expect(page.get_by_text("无活动心跳")).to_be_visible()
                page.screenshot(path=tmp_path / "overview.png")

                for path, title in (("accounts", "账号"), ("tasks", "任务"), ("settings", "设置")):
                    page.goto(origin + "/" + path)
                    expect(page.get_by_role("heading", name=title, exact=True)).to_be_visible()
                    expect(page.get_by_role("alert")).to_have_count(0)

                page.goto(origin + "/works")
                page.get_by_role("button", name="登记本机作品").click()
                page.get_by_label("素材根目录").fill(str(directory))
                page.get_by_role("button", name="预览配置").click()
                expect(page.get_by_text("合并为多 P 稿件")).to_be_visible()
                page.get_by_role("button", name="仅登记作品").click()
                expect(page.get_by_role("link", name="查看作品")).to_be_visible()
                assert environment.http.get("/tasks").json()["items"] == []

                page.get_by_role("button", name="提交上传任务").click()
                task_link = page.get_by_role("link", name="查看任务", exact=False)
                expect(task_link).to_be_visible()
                task_path = task_link.get_attribute("href")
                assert task_path
                task_id = task_path.rsplit("/", 1)[-1]
                task_link.click()

                expect(page.get_by_text("等待执行", exact=True).first).to_be_visible()
                expect(page.get_by_role("heading", name="事件时间线")).to_be_visible()
                page.get_by_role("button", name="取消任务").click()
                page.get_by_role("button", name="确认", exact=True).click()
                expect(page.locator("header .status")).to_have_text("已取消")

                page.get_by_role("button", name="重新提交").click()
                page.get_by_role("button", name="确认", exact=True).click()
                page.get_by_text("已提交新一轮任务").get_by_role("link").click()
                new_task = page.url.rsplit("/", 1)[-1]
                assert new_task != task_id

                environment.start("worker")
                expect(page.locator("header .status")).to_have_text("已成功", timeout=45000)
                expect(page.get_by_text("投稿回执", exact=True)).to_be_visible()
                page.screenshot(path=tmp_path / "task.png")

                tasks = environment.http.get("/tasks", params={"sort": "newest", "limit": 1}).json()
                assert tasks["items"][0]["id"] == new_task
                assert (
                    environment.http.get(
                        "/tasks",
                        params={
                            "sort": "newest",
                            "cursor": tasks["next_cursor"],
                            "platform": "fake",
                        },
                    ).json()["items"][0]["id"]
                    == task_id
                )

                page.goto(origin + "/tasks")
                page.get_by_label("状态").select_option("CANCELLED")
                page.get_by_role("button", name="筛选").click()
                expect(page.locator("tbody tr")).to_have_count(1)
                expect(page.locator("tbody .status")).to_have_text("已取消")

                page.goto(origin + "/schedules")
                page.get_by_role("button", name="新建规则").click()
                page.get_by_label("作品父目录").fill(str(tmp_path))
                page.get_by_role("button", name="保存").click()
                expect(page.get_by_text("每日 09:00:00")).to_be_visible()
                page.get_by_role("button", name="编辑").click()
                page.get_by_label("频率").select_option("weekly")
                page.get_by_label("星期").select_option("3")
                page.get_by_role("button", name="保存").click()
                expect(page.get_by_text("星期三 09:00:00")).to_be_visible()
                page.get_by_role("button", name="停用", exact=True).click()
                expect(page.get_by_text("已停用", exact=False)).to_be_visible()
                page.get_by_role("button", name="启用", exact=True).click()
                expect(page.get_by_text("已启用", exact=False)).to_be_visible()

                assert not errors, errors
            assert environment.http.get("/tasks/" + new_task).json()["status"] == "SUCCEEDED"
    finally:
        environment.close()


def test_external_browser_cors_submission_and_restart_lookup(tmp_path, work_factory):
    playwright = require_browser_prerequisites()
    external_directory, _ = work_factory()
    environment = Environment(tmp_path)
    environment.env.pop("UPLOAD_PLATFORM_BILIBILI_CONFIG", None)
    data = tmp_path / "data"

    try:
        with _external_origin_page() as external_origin:
            with dashboard_server(environment, data_dir=data):
                wait_until(lambda: environment.http.get("/system/health").is_success)
                environment.start("worker")
                origin = environment.url
                with launch_chrome(playwright) as browser:
                    page = browser.new_page()
                    errors = []
                    page.on("pageerror", lambda error: errors.append(str(error)))
                    page.goto(external_origin + "/external")

                    requests = []
                    network = page.context.new_cdp_session(page)
                    network.send("Network.enable")
                    network.on("Network.requestWillBeSent", lambda event: requests.append(event))

                    outside_post = page.evaluate(
                        """async ({origin, directory, manifest}) => {
                              const url = origin + '/api/v1/submissions';
                              const body = { asset_root: directory, manifest_path: manifest };
                              const headers = { 'Content-Type': 'application/json' };
                              const preview = await (await fetch(url + '/preview', {
                                method:'POST', credentials:'omit', headers, body:JSON.stringify(body)
                              })).json();
                              const key = crypto.randomUUID();
                              const post = await fetch(url, {
                                method:'POST', credentials:'omit',
                                headers:{...headers, 'Idempotency-Key':key},
                                body:JSON.stringify({preview_id:preview.preview_id})
                              });
                              const lookup = await fetch(url + '/result', {
                                credentials:'omit', headers:{'Idempotency-Key':key}
                              });
                              const missing = await fetch(url + '/result', {
                                credentials:'omit', headers:{'Idempotency-Key':crypto.randomUUID()}
                              });
                              return {key, status:post.status, accepted:await post.json(),
                                      found:await lookup.json(), missing:await missing.json()};
                            }""",
                        {
                            "origin": origin,
                            "directory": str(external_directory),
                            "manifest": str(external_directory / "upload.yaml"),
                        },
                    )
                    assert any(
                        sent["request"]["method"] == "OPTIONS"
                        and sent["request"]["url"].endswith("/submissions")
                        for sent in requests
                    )
                    assert outside_post["status"] == 201
                    assert outside_post["accepted"] == outside_post["found"]
                    assert outside_post["missing"]["code"] == "submission_not_found"
                    outside_task = outside_post["accepted"]["task_ids"][0]
                    wait_until(
                        lambda: (
                            environment.http.get("/tasks/" + outside_task).json()["status"]
                            == "SUCCEEDED"
                        )
                    )
                    assert not errors, errors

            config_file = external_directory / "upload.yaml"
            config_file.rename(config_file.with_suffix(".offline"))

            with dashboard_server(environment, data_dir=data):
                wait_until(lambda: environment.http.get("/system/health").is_success)
                restored = environment.http.get(
                    "/submissions/result", headers={"Idempotency-Key": outside_post["key"]}
                )
                assert restored.status_code == 200 and restored.json() == outside_post["accepted"]
                assert len(environment.http.get("/tasks").json()["items"]) == 1
    finally:
        environment.close()
