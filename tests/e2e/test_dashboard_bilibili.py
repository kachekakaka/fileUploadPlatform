"""Dashboard Bilibili 扫码登录与 601 结果待核验提示端到端测试。"""

from uuid import uuid4

from helpers.bilibili_cases import prepare_bilibili_fixture_cases, write_json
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


def test_dashboard_browser_login_fixture(tmp_path):
    playwright = require_browser_prerequisites()
    fixture = configure_bilibili_login_fixture(tmp_path, with_qr_gate=True)
    environment = Environment(tmp_path)
    environment.env.update(
        UPLOAD_PLATFORM_BILIBILI_CONFIG=str(fixture["config"]),
        BUE_FIXTURE_CONTROL=str(fixture["control"]),
    )
    try:
        with dashboard_server(environment, data_dir=tmp_path / "data"):
            wait_until(lambda: environment.http.get("/system/health").is_success)
            with launch_chrome(playwright) as browser:
                context = browser.new_context()
                page = context.new_page()
                expect = playwright.expect
                page.goto(environment.url + "/accounts")
                add = page.get_by_role("button", name="添加 Bilibili 账号")
                expect(add).to_be_enabled()
                assert environment.http.get("/account-login-sessions").json() == {"items": []}

                add.click()
                page.get_by_role("button", name="开始扫码", exact=True).click()
                qr = page.get_by_role("img", name="Bilibili 扫码登录二维码")
                expect(qr).to_be_visible(timeout=12000)
                first = qr.get_attribute("src")
                assert first
                image = environment.http.get(first.removeprefix("/api/v1"))
                assert image.status_code == 200 and image.headers["cache-control"] == "no-store"

                page.reload()
                expect(qr).to_have_attribute("src", first)
                page.get_by_role("button", name="取消扫码").click()
                expect(page.get_by_text("已取消", exact=True)).to_be_visible(timeout=12000)
                expect(qr).to_have_count(0)

                page.get_by_role("button", name="重新扫码").click()
                expect(qr).to_be_visible(timeout=12000)
                assert qr.get_attribute("src") != first

                fixture["gate"].touch()
                expect(page.get_by_text("登录完成")).to_be_visible(timeout=12000)
                expect(page.get_by_text("MID 42")).to_be_visible()
                expect(qr).to_have_count(0)
                assert not context.cookies()
                assert page.url.endswith("/accounts")
    finally:
        environment.close()


def test_dashboard_bilibili_601_keeps_the_original_task_uncertain(tmp_path, work_factory):
    playwright = require_browser_prerequisites()
    cases = prepare_bilibili_fixture_cases(tmp_path, work_factory)
    config = tmp_path / "engine.json"
    control = tmp_path / "control.json"
    environment = Environment(tmp_path)
    environment.env.update(
        UPLOAD_PLATFORM_BILIBILI_CONFIG=str(config),
        BUE_FIXTURE_CONTROL=str(control),
    )
    hint = "B 站尚未确认收稿，可能需要本人验证。请先查回原任务，避免重复投稿。"
    try:
        with dashboard_server(environment, data_dir=tmp_path / "data"):
            wait_until(lambda: environment.http.get("/system/health").is_success)
            assert environment.cli("account", "login")["operation_result"]["status"] == "SUCCEEDED"
            worker = environment.start("worker")
            paths = []
            with launch_chrome(playwright) as browser:
                page = browser.new_page()
                for name, code in (("single", 601), ("multi", 602)):
                    case = cases[name]
                    write_json(control, {"submit_response_code": code, "query_failure": True})
                    environment.cli("work", "register", "--dir", case["directory"])
                    response = environment.http.post(
                        f"/works/{case['work_id']}/submit",
                        headers={"Idempotency-Key": str(uuid4())},
                        json={"retry_policy": {"max_attempts": 2, "retry_delays_seconds": [0]}},
                    )
                    response.raise_for_status()
                    path = "/tasks/" + response.json()["tasks"][0]["task_id"]
                    paths.append(path)
                    wait_until(lambda: environment.http.get(path).json()["status"] == "UNCERTAIN")
                    wait_until(
                        lambda: any(
                            q["status"] == "FINISHED"
                            for q in environment.http.get(path + "/queries").json()["items"]
                        )
                    )
                    page.goto(environment.url + path)
                    playwright.expect(page.locator(".status")).to_have_text("结果待核验")
                    if code == 601:
                        for reload in (False, True):
                            if reload:
                                page.reload()
                            playwright.expect(page.get_by_text(hint, exact=True)).to_be_visible()
                        worker.terminate()
                        worker.wait(timeout=10)
                        worker = environment.start("worker")
                    else:
                        playwright.expect(
                            page.get_by_text("远端结果待核验。", exact=False)
                        ).to_be_visible()
                        playwright.expect(page.get_by_text(hint, exact=True)).to_have_count(0)

            for path in paths:
                task = environment.http.get(path).json()
                assert task["status"] == "UNCERTAIN" and task["attempt_count"] == 1
                assert task["receipt"] is None
            assert len(list((tmp_path / "data/executions").glob("*/fixture-received.json"))) == 2
    finally:
        environment.close()
