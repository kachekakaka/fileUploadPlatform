"""第一批前端连接收敛、扫码合并去空转与千级分页/筛选的真实 Chrome 浏览器端到端测试。"""

import time

from sqlalchemy import insert, update

from conftest import live_api
from helpers.browser_e2e import CHROME_SKIP, launch_chrome, require_browser_prerequisites
from helpers.stub_engines import configure_stub_engines
from upload_platform.application.contracts import Registration, Submission
from upload_platform.domain.core import now, uid
from upload_platform.infrastructure import database as db

pytestmark = CHROME_SKIP


def test_task_detail_sse_convergence_and_progress_no_storm(database, service, work_factory):
    playwright = require_browser_prerequisites()
    expect = playwright.expect

    # 准备三个任务：已成功（终态）、结果待核验（终态）、执行中（活跃态）
    created = []
    for _ in range(3):
        directory, manifest = work_factory()
        service.registration(uid(), Registration(directory=str(directory), manifest=manifest))
        _, res = service.submit(manifest["work"]["id"], uid(), Submission())
        created.append(res["tasks"][0]["task_id"])
    succeeded_id, uncertain_id, running_id = created

    with database.transaction() as conn:
        conn.execute(
            update(db.tasks)
            .where(db.tasks.c.id == succeeded_id)
            .values(status="SUCCEEDED", completed_at=now())
        )
        conn.execute(
            update(db.tasks)
            .where(db.tasks.c.id == uncertain_id)
            .values(status="UNCERTAIN", completed_at=now())
        )
        conn.execute(update(db.tasks).where(db.tasks.c.id == running_id).values(status="RUNNING"))

    with live_api(service) as origin:
        with launch_chrome(playwright) as browser:
            context = browser.new_context(viewport={"width": 1280, "height": 900})
            page = context.new_page()
            errors = []
            requests = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.on("request", lambda req: requests.append(req.url))

            # 1. 打开已成功与待核验任务详情：不应建立任何 SSE 连接
            for tid, label in ((succeeded_id, "已成功"), (uncertain_id, "结果待核验")):
                requests.clear()
                page.goto(f"{origin}/tasks/{tid}")
                expect(page.locator("header .status")).to_have_text(label)
                time.sleep(0.8)
                assert not any("/events/stream" in u for u in requests), requests

            # 2. 打开运行中任务详情：应建立 SSE，纯进度事件仅更新时间线而不重拉详情/尝试/查询/核验
            requests.clear()
            page.goto(f"{origin}/tasks/{running_id}")
            expect(page.locator("header .status")).to_have_text("执行中")
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not any("/events/stream" in u for u in requests):
                time.sleep(0.05)
            assert any(f"/tasks/{running_id}/events/stream" in u for u in requests), requests

            # 清空初始加载请求记录，注入 3 条纯进度事件
            time.sleep(0.3)
            requests.clear()
            with database.transaction() as conn:
                for seq in range(1, 4):
                    db.add_event(
                        conn,
                        running_id,
                        "engine.progress",
                        {"sequence": seq, "phase": "uploading_chunks"},
                        task_id=running_id,
                        at=now(),
                    )
            expect(page.locator(".timeline li")).to_have_count(4, timeout=5000)
            time.sleep(0.6)
            reloaded = [
                u for u in requests if f"/tasks/{running_id}" in u and "/events/stream" not in u
            ]
            assert reloaded == [], f"pure progress event triggered reloads: {reloaded}"

            # 3. 注入状态迁移至终态：触发刷新更新状态并关闭 SSE（不触发 queries/resolutions 无关重拉）
            requests.clear()
            with database.transaction() as conn:
                conn.execute(
                    update(db.tasks)
                    .where(db.tasks.c.id == running_id)
                    .values(status="SUCCEEDED", completed_at=now())
                )
                db.add_event(
                    conn,
                    running_id,
                    "task.succeeded",
                    {"exit_proof": "job_empty_and_host_exited"},
                    task_id=running_id,
                    at=now(),
                )
            expect(page.locator("header .status")).to_have_text("已成功", timeout=5000)
            assert not any(
                u.endswith("/queries") or u.endswith("/resolutions") for u in requests
            ), requests
            assert not errors


def test_accounts_single_login_session_request_and_no_idle_poll(database, service, tmp_path):
    playwright = require_browser_prerequisites()
    expect = playwright.expect
    configure_stub_engines(database, tmp_path, tag="ux")

    with live_api(service) as origin:
        with launch_chrome(playwright) as browser:
            context = browser.new_context(viewport={"width": 1280, "height": 900})
            page = context.new_page()
            errors = []
            login_reqs = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.on(
                "request",
                lambda req: (
                    login_reqs.append(req.url) if "/account-login-sessions" in req.url else None
                ),
            )

            page.goto(f"{origin}/accounts")
            expect(page.get_by_role("heading", name="账号", exact=True)).to_be_visible()
            expect(page.get_by_role("button", name="添加 Bilibili 账号")).to_be_enabled()
            expect(page.get_by_role("button", name="添加 百度网盘 账号")).to_be_enabled()

            # 停留 3 秒（超过原 2 秒定时器周期），验证仅发出 1 次活跃会话请求且无后续空转轮询
            time.sleep(3.0)
            assert len(login_reqs) == 1, login_reqs
            assert login_reqs[0].endswith("/api/v1/account-login-sessions?active=true")

            # 验证两个平台合并后保留原有按钮文案
            page.get_by_role("button", name="添加 Bilibili 账号").click()
            expect(page.get_by_role("button", name="开始扫码", exact=True)).to_be_visible()
            page.get_by_role("button", name="添加 百度网盘 账号").click()
            expect(page.get_by_role("button", name="开始百度扫码", exact=True)).to_be_visible()
            assert not errors


def test_baidu_preview_and_batch_detail_pagination_and_status_filter(database, service, tmp_path):
    playwright = require_browser_prerequisites()
    expect = playwright.expect
    configure_stub_engines(database, tmp_path, tag="ux")

    with database.transaction() as conn:
        conn.execute(
            insert(db.accounts).values(
                id=uid(),
                platform="baidu",
                reference="acc-baidu-pager",
                display_name="分页测试账号",
                concurrency_limit=1,
                remote_user_id="314159",
                credential_reference="cred-pager",
                enabled=True,
            )
        )

    # 构造 105 个子目录 + 115 个文件的大文件夹（超过单页 100 条阈值）
    folder = tmp_path / "big_folder"
    folder.mkdir()
    for d in range(105):
        (folder / f"dir_{d:03d}").mkdir()
    for f in range(115):
        (folder / f"dir_{f % 105:03d}" / f"file_{f:03d}.txt").write_bytes(b"data")

    with live_api(service) as origin:
        with launch_chrome(playwright) as browser:
            context = browser.new_context(viewport={"width": 1320, "height": 900})
            page = context.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))

            # 1. 网盘上传预览页：目录（106含顶层）与文件（115）各自独立按 100 条分页
            page.goto(f"{origin}/upload")
            expect(page.get_by_role("heading", name="百度网盘手动上传")).to_be_visible()
            page.get_by_label("本机绝对路径").fill(str(folder))
            page.get_by_role("button", name="加入清单").click()
            page.get_by_role("button", name="生成私有草稿并预览文件树").click()
            expect(page.get_by_role("heading", name="3. 预览实际文件树并确认提交")).to_be_visible(
                timeout=15000
            )

            dir_nav = page.get_by_role("navigation", name="预览目录分页")
            file_nav = page.get_by_role("navigation", name="预览文件分页")
            expect(dir_nav).to_contain_text("第 1 / 2 页")
            expect(file_nav).to_contain_text("第 1 / 2 页")

            # 默认第 1 页仅挂载 100 行而非全量 115 行
            file_details = page.locator("details", has_text="待上传文件（115）")
            expect(file_details.locator("tbody tr")).to_have_count(100)
            file_nav.get_by_role("button", name="下一页").click()
            expect(file_nav).to_contain_text("第 2 / 2 页")
            expect(file_details.locator("tbody tr")).to_have_count(15)

            # 2. 提交生成受理批次，跳转至批次详情页验证分页、筛选与自动刷新保页/越界回退
            page.get_by_role("button", name="确认冻结清单并提交上传").click()
            expect(page.get_by_role("heading", name="受理批次详情")).to_be_visible(timeout=15000)
            batch_id = page.url.rsplit("/", 1)[-1]

            # 调整 5 个文件任务为 FAILED、10 个文件任务为 SUCCEEDED（其余 100 个保持活跃）
            with database.transaction() as conn:
                task_rows = db.many(
                    conn,
                    db.batch_members.select()
                    .where(
                        db.batch_members.c.batch_id == batch_id,
                        db.batch_members.c.member_kind == "task",
                    )
                    .order_by(db.batch_members.c.position),
                )
                tids = [r["task_id"] for r in task_rows]
                conn.execute(
                    update(db.tasks)
                    .where(db.tasks.c.id.in_(tids[:5]))
                    .values(status="FAILED", completed_at=now())
                )
                conn.execute(
                    update(db.tasks)
                    .where(db.tasks.c.id.in_(tids[5:15]))
                    .values(status="SUCCEEDED", completed_at=now())
                )

            page.get_by_role("button", name="刷新").click()
            filter_group = page.get_by_role("group", name="状态筛选")
            expect(filter_group.get_by_role("button", name="异常（5）")).to_be_visible()
            expect(filter_group.get_by_role("button", name="已成功（10）")).to_be_visible()

            # 翻至文件任务第 2 页（15 条），等待 2.5s 自动刷新后确认仍保持第 2 页
            task_section = page.locator("section.panel", has_text="文件上传任务（115）")
            task_nav = page.get_by_role("navigation", name="批次文件分页")
            expect(task_section.locator("tbody tr")).to_have_count(100)
            task_nav.get_by_role("button", name="下一页").click()
            expect(task_nav).to_contain_text("第 2 / 2 页")
            expect(task_section.locator("tbody tr")).to_have_count(15)
            time.sleep(2.5)
            expect(task_nav).to_contain_text("第 2 / 2 页")

            # 切换「异常」筛选：仅显示 5 条失败项且不显示多余翻页条
            filter_group.get_by_role("button", name="异常（5）").click()
            expect(
                page.locator("section.panel", has_text="文件上传任务（5 / 115）").locator(
                    "tbody tr"
                )
            ).to_have_count(5)
            expect(page.get_by_role("navigation", name="批次文件分页")).to_have_count(0)

            # 切换「已成功」筛选：仅显示 10 条成功项
            filter_group.get_by_role("button", name="已成功（10）").click()
            expect(
                page.locator("section.panel", has_text="文件上传任务（10 / 115）").locator(
                    "tbody tr"
                )
            ).to_have_count(10)

            # 切回「全部」，进入目录分页第 2 页，然后把所有目录改成 SUCCEEDED 并切「进行中」再缩减页数验证自动回退
            filter_group.get_by_role("button", name="进行中（").click()
            dir_nav_batch = page.get_by_role("navigation", name="批次目录分页")
            expect(dir_nav_batch).to_contain_text("第 1 / 2 页")
            dir_nav_batch.get_by_role("button", name="下一页").click()
            expect(dir_nav_batch).to_contain_text("第 2 / 2 页")

            # 把前 20 个目录标记为 SUCCEEDED，使「进行中」目录数从 106 降到 86（总页数 2 -> 1）
            with database.transaction() as conn:
                dir_rows = db.many(
                    conn,
                    db.batch_members.select()
                    .where(
                        db.batch_members.c.batch_id == batch_id,
                        db.batch_members.c.member_kind == "directory_operation",
                    )
                    .order_by(db.batch_members.c.position),
                )
                dids = [r["directory_operation_id"] for r in dir_rows[:20]]
                conn.execute(
                    update(db.directory_operations)
                    .where(db.directory_operations.c.id.in_(dids))
                    .values(status="SUCCEEDED", completed_at=now())
                )

            # 下一次 2s 自动刷新后，页码自动回退到第 1 页并展示剩余 86 条而非空白表
            expect(page.get_by_role("navigation", name="批次目录分页")).to_have_count(
                0, timeout=6000
            )
            expect(
                page.locator("section.panel", has_text="远端目录操作（86 / 106）").locator(
                    "tbody tr"
                )
            ).to_have_count(86)
            assert not errors


def test_task_detail_collection_sse_lifecycle(database, service, work_factory):
    playwright = require_browser_prerequisites()
    expect = playwright.expect

    # 准备两个带合集快照的任务：一个 FAILED（归集为 awaiting_upload，不应开 SSE），
    # 另一个 SUCCEEDED 且归集失败（初始不开 SSE，点击重试归集后重开 SSE，joined 后关闭）。
    ids = []
    for _ in range(2):
        directory, manifest = work_factory()
        service.registration(uid(), Registration(directory=str(directory), manifest=manifest))
        _, res = service.submit(manifest["work"]["id"], uid(), Submission())
        ids.append(res["tasks"][0]["task_id"])
    failed_id, retry_id = ids
    account_id = service.task(failed_id)["account_id"]

    with database.transaction() as conn:
        for tid, status in ((failed_id, "FAILED"), (retry_id, "SUCCEEDED")):
            row = db.get(conn, db.tasks, tid)
            snap = {**row["snapshot"], "collection_name": "测试合集"}
            conn.execute(
                update(db.tasks)
                .where(db.tasks.c.id == tid)
                .values(status=status, snapshot=snap, completed_at=now())
            )
        conn.execute(
            insert(db.collection_jobs).values(
                id=uid(),
                task_id=retry_id,
                account_id=account_id,
                name="测试合集",
                state="failed",
                aid=12345,
                bvid="BV1test00001",
                error="临时失败",
                due=now(),
            )
        )

    with live_api(service) as origin:
        with launch_chrome(playwright) as browser:
            context = browser.new_context(viewport={"width": 1280, "height": 900})
            page = context.new_page()
            errors = []
            streams = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.on(
                "request",
                lambda req: streams.append(req.url) if "/events/stream" in req.url else None,
            )

            # 1. 带合集但任务已 FAILED（awaiting_upload）：绝不建立 SSE
            streams.clear()
            page.goto(f"{origin}/tasks/{failed_id}")
            expect(page.locator("header .status")).to_have_text("失败")
            time.sleep(0.8)
            assert streams == [], streams

            # 2. 已成功但归集为 failed（非自动推进态）：初始不建立 SSE
            streams.clear()
            page.goto(f"{origin}/tasks/{retry_id}")
            expect(page.get_by_text("已投稿，归集失败")).to_be_visible()
            time.sleep(0.8)
            assert streams == [], streams

            # 3. 点击「重试加入合集」后进入 pending，自动重新建立 SSE；随后加入合集完成更新页面
            page.get_by_role("button", name="重试加入合集").click()
            expect(page.get_by_text("已投稿，待归集")).to_be_visible(timeout=5000)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not streams:
                time.sleep(0.05)
            assert any(f"/tasks/{retry_id}/events/stream" in u for u in streams), streams

            with database.transaction() as conn:
                conn.execute(
                    update(db.collection_jobs)
                    .where(db.collection_jobs.c.task_id == retry_id)
                    .values(state="joined", season_id=999, error=None)
                )
                db.add_event(
                    conn,
                    retry_id,
                    "collection.updated",
                    {"state": "joined", "season_id": 999},
                    task_id=retry_id,
                    at=now(),
                )
            expect(page.get_by_text("已投稿，已加入")).to_be_visible(timeout=5000)
            assert not errors


def test_task_detail_event_window_load_earlier_and_sse_trim(database, service, work_factory):
    """接缝 2（真实 Chrome）：上千条历史事件任务详情首屏仅 1 次请求拉取最新 200 条、支持按需加载更早与窗口封顶。"""
    playwright = require_browser_prerequisites()
    expect = playwright.expect

    directory, manifest = work_factory()
    service.registration(uid(), Registration(directory=str(directory), manifest=manifest))
    _, res = service.submit(manifest["work"]["id"], uid(), Submission())
    task_id = res["tasks"][0]["task_id"]

    # 将任务置为 RUNNING 并预置 1,050 条历史事件（含初始 1 条总计 1,051 条）
    at = now()
    with database.transaction() as conn:
        conn.execute(update(db.tasks).where(db.tasks.c.id == task_id).values(status="RUNNING"))
        for idx in range(2, 1052):
            db.add_event(
                conn,
                task_id,
                "engine.progress",
                {"sequence": idx, "phase": "uploading_chunks", "marker": f"ev-{idx}"},
                task_id=task_id,
                at=at + idx,
                sequence=idx,
            )

    with live_api(service) as origin:
        with launch_chrome(playwright) as browser:
            context = browser.new_context(viewport={"width": 1280, "height": 900})
            page = context.new_page()
            errors = []
            event_reqs = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.on(
                "request",
                lambda req: (
                    event_reqs.append(req.url)
                    if f"/tasks/{task_id}/events" in req.url and "/events/stream" not in req.url
                    else None
                ),
            )

            # 1. 首屏打开：仅发 1 次 /events 请求，DOM 恰好渲染最新 200 条（seq 852..1051）并出现“加载更早事件”按钮
            page.goto(f"{origin}/tasks/{task_id}")
            expect(page.locator("header .status")).to_have_text("执行中", timeout=5000)
            expect(page.locator(".timeline li")).to_have_count(200, timeout=5000)
            load_more = page.get_by_role("button", name="加载更早事件")
            expect(load_more).to_be_visible()
            assert len(event_reqs) == 1, event_reqs
            assert "after_sequence=" not in event_reqs[0], event_reqs

            # 2. SSE 实时推入 5 条新事件（seq 1052..1056）：仍在 200 条窗口内自动裁掉最旧 5 条，总数保持 200
            time.sleep(0.4)
            with database.transaction() as conn:
                for idx in range(1052, 1057):
                    db.add_event(
                        conn,
                        task_id,
                        "engine.progress",
                        {"sequence": idx, "phase": "uploading_chunks", "marker": f"ev-{idx}"},
                        task_id=task_id,
                        at=at + idx,
                        sequence=idx,
                    )
            expect(page.locator(".timeline li").last).to_contain_text("ev-1056", timeout=5000)
            expect(page.locator(".timeline li")).to_have_count(200)
            expect(page.locator(".timeline li").first).to_contain_text("ev-857")

            # 3. 连续点击“加载更早事件”4 次（200 -> 400 -> 600 -> 800 -> 1000）：触发 1,000 条硬上限封顶并显示提示
            for expected_count in (400, 600, 800, 1000):
                load_more.click()
                expect(page.locator(".timeline li")).to_have_count(expected_count, timeout=5000)
            assert any("before_sequence=857" in u for u in event_reqs), event_reqs
            expect(page.locator(".timeline li").first).to_contain_text("ev-57")
            expect(load_more).to_be_hidden(timeout=5000)
            expect(page.get_by_text("已达页面展示上限（1000 条）")).to_be_visible()
            assert not errors
