"""第一批内部提速与去空转：接口批量化、单请求复用、批量路径去重与大 IN 分批。"""

from collections import Counter
from contextlib import contextmanager
from pathlib import Path
import threading

from fastapi.testclient import TestClient
from sqlalchemy import event, insert, select

from helpers.stub_engines import configure_stub_engines
from upload_platform.adapters.baidu.config import BaiduEngineConfig
from upload_platform.adapters.bilibili.config import EngineConfig
from upload_platform.api.app import create_app
from upload_platform.application.contracts import Empty, Registration, ScheduleRequest, Submission
from upload_platform.application.manifest import validate_manifest
from upload_platform.application.service import cascade_block_dependents
from upload_platform.application.submissions import (
    AutomaticSubmission,
    UnifiedSubmissions,
    version as config_version,
)
from upload_platform.domain.core import now, uid
from upload_platform.infrastructure import database as db
from upload_platform.scheduling.runtime import ScheduleService, Scheduler


@contextmanager
def trace_sql(database):
    counts = Counter()

    def listener(conn, cursor, statement, params, context, executemany):
        if threading.current_thread().name == "baidu-jobs":
            return
        upper = statement.lstrip().upper()
        if upper == "BEGIN IMMEDIATE":
            counts["begin_immediate"] += 1
        elif upper == "BEGIN":
            counts["begin_read"] += 1
        elif upper.startswith("SELECT"):
            counts["select"] += 1
        elif upper.startswith(("INSERT", "UPDATE", "DELETE")):
            counts["write"] += 1

    event.listen(database.engine, "before_cursor_execute", listener)
    try:
        yield counts
    finally:
        event.remove(database.engine, "before_cursor_execute", listener)


def test_list_and_summary_endpoints_eliminate_n_plus_1(database, service, work_factory, tmp_path):
    configure_stub_engines(database, tmp_path)
    # 1. 创建 15 个作品并提交
    work_ids = []
    first_task_id = None
    for _ in range(15):
        directory, manifest = work_factory()
        service.registration(uid(), Registration(directory=str(directory), manifest=manifest))
        _, sub = service.submit(manifest["work"]["id"], uid(), Submission())
        work_ids.append(manifest["work"]["id"])
        if first_task_id is None:
            first_task_id = sub["tasks"][0]["task_id"]

    # 2. 创建 12 个定时规则与对应运行摘要记录
    sched_parent = tmp_path / "sched_parent"
    sched_parent.mkdir()
    schedules = ScheduleService(service)
    first_sched_id = None
    for i in range(12):
        _, sched = schedules.create(
            uid(),
            ScheduleRequest(
                parent_directory=str(sched_parent),
                kind="daily",
                local_time="00:00:01",
                timezone="UTC",
            ),
        )
        if first_sched_id is None:
            first_sched_id = sched["id"]
        with database.transaction() as conn:
            run_id = uid()
            conn.execute(
                insert(db.runs).values(
                    id=run_id,
                    schedule_id=sched["id"],
                    version=1,
                    planned_at=now() - 10 - i,
                    started_at=now() - 10 - i,
                    first_missed_at=now() - 10 - i,
                    merged_count=1,
                    config=sched["config"],
                    status="COMPLETED",
                    candidates=["a", "b"],
                    generation=1,
                )
            )
            rw_id = uid()
            conn.execute(
                insert(db.run_works).values(
                    id=rw_id,
                    run_id=run_id,
                    directory="a",
                    work_id=work_ids[0],
                    status="DISPATCHED",
                )
            )
            conn.execute(
                insert(db.run_tasks).values(
                    id=uid(),
                    run_id=run_id,
                    run_work_id=rw_id,
                    task_id=first_task_id,
                    created=True,
                )
            )

    # 3. 写入 10 条已完成扫码会话
    baidu_acc_id = uid()
    with database.transaction() as conn:
        conn.execute(
            insert(db.accounts).values(
                id=baidu_acc_id,
                platform="baidu",
                reference="acc-baidu-sess",
                display_name="Baidu",
                concurrency_limit=1,
                remote_user_id="123456",
                credential_reference="cred-sess",
                enabled=True,
            )
        )
        for i in range(10):
            conn.execute(
                insert(db.account_maintenance).values(
                    id=uid(),
                    platform="baidu",
                    account_id=baidu_acc_id,
                    kind="login",
                    status="SUCCEEDED",
                    generation=1,
                    execution={
                        "login_session": {
                            "version": 1,
                            "revision": 2,
                            "phase": "finished",
                            "outcome": "succeeded",
                            "cancel_requested": False,
                            "error": None,
                        }
                    },
                    created_at=now() - i,
                    updated_at=now() - i,
                )
            )

    app = create_app(config=database.config, database=database, service=service)
    with TestClient(app, base_url=database.config.api_url) as client:
        # 跳过 lifespan 启动期 JobObserver 首次后台刷新，确保仅统计接口本身查询
        assert client.get("/api/v1/system/health").status_code == 200
        # GET /works 批量查询：单事务、常量级 SELECT，返回与单个 GET /works/{id} 完全一致
        with trace_sql(database) as s:
            r_works = client.get("/api/v1/works?limit=50")
        assert r_works.status_code == 200
        items = r_works.json()["items"]
        assert len(items) == 15
        assert s["begin_read"] == 1 and s["select"] <= 6, s
        single = client.get(f"/api/v1/works/{items[0]['id']}").json()
        assert items[0] == single

        # GET /schedules?view=summary 批量聚合查询
        with trace_sql(database) as s:
            r_sched = client.get("/api/v1/schedules?limit=50&view=summary")
        assert r_sched.status_code == 200
        sched_items = r_sched.json()["items"]
        assert len(sched_items) == 12
        assert all(item["recent_run"]["created_tasks"] == 1 for item in sched_items)
        assert all(item["recent_run"]["discovered"] == 2 for item in sched_items)
        assert s["begin_read"] <= 2 and s["select"] <= 6, s

        # GET /account-login-sessions 批量查询且不触发无用 waiting_reason
        with trace_sql(database) as s:
            r_sess = client.get("/api/v1/account-login-sessions?active=false")
        assert r_sess.status_code == 200
        sess_items = r_sess.json()["items"]
        assert len(sess_items) == 10
        assert all(item["account_summary"]["id"] == baidu_acc_id for item in sess_items)
        assert s["begin_read"] == 1 and s["select"] <= 4, s

        # GET /works/{id}/tasks 与 GET /schedules/{id}/runs 轻量存在性校验
        with trace_sql(database) as s:
            assert client.get(f"/api/v1/works/{work_ids[0]}/tasks").status_code == 200
        assert s["select"] <= 3, s

        with trace_sql(database) as s:
            assert client.get(f"/api/v1/schedules/{first_sched_id}/runs").status_code == 200
        assert s["select"] <= 2, s

        # 不存在的资源仍返回 404
        assert client.get(f"/api/v1/works/{uid()}/tasks").status_code == 404
        assert client.get(f"/api/v1/schedules/{uid()}/runs").status_code == 404


def test_single_request_reuse_for_overview_platforms_and_details(
    database, service, work_factory, tmp_path, monkeypatch
):
    bili, baidu = configure_stub_engines(database, tmp_path)
    # 创建一个百度账号 + 文件集（得到一个任务和一个目录操作）
    baidu_acc_id = uid()
    with database.transaction() as conn:
        conn.execute(
            insert(db.accounts).values(
                id=baidu_acc_id,
                platform="baidu",
                reference="acc-baidu-detail",
                display_name="BaiduDetail",
                concurrency_limit=1,
                remote_user_id="654321",
                credential_reference="cred-detail",
                enabled=True,
            )
        )
    fs_root = tmp_path / "fs_detail"
    (fs_root / "dir1").mkdir(parents=True)
    (fs_root / "dir1" / "f1.bin").write_bytes(b"abc")
    manifest = {
        "version": 2,
        "work": {"id": uid(), "ready": True, "title": "详情复用测试"},
        "assets": {"files": [{"id": "f1", "path": "dir1/f1.bin"}]},
        "upload_units": [
            {
                "id": "u1",
                "mode": "file_set",
                "directories": [{"id": "d1", "relative_path": "dir1"}],
                "files": [{"asset": "f1", "relative_path": "dir1/f1.bin"}],
                "targets": [
                    {
                        "platform": "baidu",
                        "account": "acc-baidu-detail",
                        "enabled": True,
                        "options": {"remote_directory": "/dst", "conflict_policy": "fail"},
                    }
                ],
            }
        ],
    }
    service.registration(uid(), Registration(directory=str(fs_root), manifest=manifest))
    _, sub = service.submit(
        manifest["work"]["id"], uid(), Submission(directory=str(fs_root), manifest=manifest)
    )
    task_id = sub["tasks"][0]["task_id"]
    dir_op_id = sub["directory_operations"][0]["directory_operation_id"]

    cap_calls = Counter()
    orig_bili_caps = EngineConfig.capabilities
    orig_baidu_caps = BaiduEngineConfig.capabilities

    def count_bili(self):
        cap_calls["bilibili"] += 1
        return orig_bili_caps(self)

    def count_baidu(self):
        cap_calls["baidu"] += 1
        return orig_baidu_caps(self)

    monkeypatch.setattr(EngineConfig, "capabilities", count_bili)
    monkeypatch.setattr(BaiduEngineConfig, "capabilities", count_baidu)

    app = create_app(config=database.config, database=database, service=service)
    with TestClient(app, base_url=database.config.api_url) as client:
        assert client.get("/api/v1/system/health").status_code == 200

        # 1. GET /platforms 单次请求每平台最多读一次 capabilities.json
        cap_calls.clear()
        with trace_sql(database) as s:
            r_plat = client.get("/api/v1/platforms")
        assert r_plat.status_code == 200
        assert cap_calls == {"bilibili": 1, "baidu": 1}, cap_calls
        assert s["begin_read"] == 1, s

        # 2. GET /system/overview 单次只读事务，且每平台最多读一次 capabilities.json
        cap_calls.clear()
        with trace_sql(database) as s:
            r_ov = client.get("/api/v1/system/overview")
        assert r_ov.status_code == 200
        assert cap_calls == {"bilibili": 1, "baidu": 1}, cap_calls
        assert s["begin_read"] == 1, s

        # 3. GET /system/capabilities 每平台最多读一次 capabilities.json
        cap_calls.clear()
        r_cap = client.get("/api/v1/system/capabilities")
        assert r_cap.status_code == 200
        assert cap_calls == {"bilibili": 1, "baidu": 1}, cap_calls

        # 4. 确认不做跨请求长期缓存：篡改 capabilities.json 后下一次请求立刻报错降级
        bili.capabilities_file.write_text("{broken json", encoding="utf-8")
        r_plat2 = client.get("/api/v1/platforms")
        assert r_plat2.status_code == 200
        bili_item = next(x for x in r_plat2.json()["items"] if x["id"] == "bilibili")
        assert bili_item["enabled"] is False
        assert bili_item["reason"] == "engine_incompatible"

        # 5. GET /tasks/{id} 与 GET /directory-operations/{id} 单事务复用对象
        with trace_sql(database) as s:
            r_task = client.get(f"/api/v1/tasks/{task_id}")
        assert r_task.status_code == 200
        assert "available_actions" in r_task.json()
        assert s["begin_read"] == 1, s

        with trace_sql(database) as s:
            r_dir = client.get(f"/api/v1/directory-operations/{dir_op_id}")
        assert r_dir.status_code == 200
        assert "available_actions" in r_dir.json()
        assert s["begin_read"] == 1, s


def test_batch_paths_eliminate_loop_queries_and_redundant_lstat(
    database, service, tmp_path, monkeypatch
):
    configure_stub_engines(database, tmp_path)
    with database.transaction() as conn:
        conn.execute(
            insert(db.accounts).values(
                id=uid(),
                platform="baidu",
                reference="acc-baidu-batch",
                display_name="BaiduBatch",
                concurrency_limit=1,
                remote_user_id="777888",
                credential_reference="cred-batch",
                enabled=True,
            )
        )

    fs_root = tmp_path / "fs_batch"
    for d in range(10):
        (fs_root / f"a/b/c/d{d}").mkdir(parents=True, exist_ok=True)
    dirs = [
        {"id": "d-a", "relative_path": "a"},
        {"id": "d-ab", "relative_path": "a/b"},
        {"id": "d-abc", "relative_path": "a/b/c"},
        *[{"id": f"d-{d}", "relative_path": f"a/b/c/d{d}"} for d in range(10)],
    ]
    files = []
    unit_files = []
    for i in range(50):
        rel = f"a/b/c/d{i % 10}/file_{i}.bin"
        (fs_root / rel).write_bytes(b"z" * 8)
        fid = f"f-{i}"
        files.append({"id": fid, "path": rel})
        unit_files.append({"asset": fid, "relative_path": rel})
    manifest = {
        "version": 2,
        "work": {"id": uid(), "ready": True, "title": "批量优化测试"},
        "assets": {"files": files},
        "upload_units": [
            {
                "id": "u-fs",
                "mode": "file_set",
                "directories": dirs,
                "files": unit_files,
                "targets": [
                    {
                        "platform": "baidu",
                        "account": "acc-baidu-batch",
                        "enabled": True,
                        "options": {"remote_directory": "/target", "conflict_policy": "fail"},
                    }
                ],
            }
        ],
    }

    # 1. validate_manifest 祖先目录去重：50 文件 + 13 目录应大幅减少重复 lstat（原 367 次）
    orig_lstat = Path.lstat
    lstat_calls = 0

    def counted_lstat(self, *args, **kwargs):
        nonlocal lstat_calls
        lstat_calls += 1
        return orig_lstat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", counted_lstat)
    validate_manifest(str(fs_root), manifest)
    monkeypatch.setattr(Path, "lstat", orig_lstat)
    assert lstat_calls <= 120, f"expected <= 120 lstats, got {lstat_calls}"

    # 2. 首次提交：新建聚合首条事件直传序号 1 + 去除新建目录多余回查，SELECT 远少于原 91 次
    import yaml

    (fs_root / "upload.yaml").write_text(
        yaml.safe_dump(manifest, allow_unicode=True), encoding="utf-8"
    )
    service.registration(uid(), Registration(directory=str(fs_root), manifest=manifest))
    with trace_sql(database) as s_submit:
        _, sub = service.submit(manifest["work"]["id"], uid(), Submission())
    assert len(sub["tasks"]) == 50 and len(sub["directory_operations"]) == 14
    assert s_submit["select"] <= 20, s_submit

    # 3. 预览：一次性拉取台账并批量取回已有任务/目录，SELECT 从 133 次降至常量级
    with trace_sql(database) as s_preview:
        prev = service.preview(manifest["work"]["id"])
    assert len(prev["expanded"]) == 50 and len(prev["expanded_directories"]) == 14
    assert all(item["existing_task"] is not None for item in prev["expanded"])
    assert s_preview["select"] <= 12, s_preview

    # 4. batch_list 不加载完整 manifest_snapshot 列，仅 SQL 投影标题
    batch_sqls = []

    def capture_batch_sql(conn, cursor, statement, params, context, executemany):
        if "FROM submission_batches" in statement:
            batch_sqls.append(statement)

    event.listen(database.engine, "before_cursor_execute", capture_batch_sql)
    try:
        blist = service.batch_list(limit=20)
    finally:
        event.remove(database.engine, "before_cursor_execute", capture_batch_sql)
    assert blist["items"][0]["title"] == "批量优化测试"
    assert batch_sqls and "AS title" in batch_sqls[0], batch_sqls
    assert ", submission_batches.manifest_snapshot," not in batch_sqls[0], batch_sqls

    # 5. cancel_batch 批量预加载自有成员并去掉末尾多余回查（原 224 次 SELECT，二次幂等/已终态原 82 次）
    batch_id = sub["batch_id"]
    with trace_sql(database) as s_cancel:
        _, cancelled = service.cancel_batch(batch_id, uid(), Empty())
    assert len(cancelled["cancelled_task_ids"]) == 50
    assert len(cancelled["cancelled_directory_operation_ids"]) == 14
    assert s_cancel["select"] <= 100, s_cancel

    with trace_sql(database) as s_cancel_again:
        _, cancelled2 = service.cancel_batch(batch_id, uid(), Empty())
    assert cancelled2["cancelled_task_ids"] == []
    assert s_cancel_again["select"] <= 12, s_cancel_again


def test_large_in_chunking_handles_over_1000_members(database, service, tmp_path):
    import yaml

    configure_stub_engines(database, tmp_path)
    with database.transaction() as conn:
        conn.execute(
            insert(db.accounts).values(
                id=uid(),
                platform="baidu",
                reference="acc-baidu-1k",
                display_name="Baidu1K",
                concurrency_limit=1,
                remote_user_id="100100",
                credential_reference="cred-1k",
                enabled=True,
            )
        )
    fs_root = tmp_path / "fs_1k"
    fs_root.mkdir()
    files = []
    unit_files = []
    for i in range(1005):
        name = f"f_{i:04d}.txt"
        (fs_root / name).write_bytes(b"1")
        fid = f"id-{i}"
        files.append({"id": fid, "path": name})
        unit_files.append({"asset": fid, "relative_path": name})
    manifest = {
        "version": 2,
        "work": {"id": uid(), "ready": True, "title": "千项分批测试"},
        "assets": {"files": files},
        "upload_units": [
            {
                "id": "u-1k",
                "mode": "file_set",
                "directories": [],
                "files": unit_files,
                "targets": [
                    {
                        "platform": "baidu",
                        "account": "acc-baidu-1k",
                        "enabled": True,
                        "options": {"remote_directory": "/bulk", "conflict_policy": "fail"},
                    }
                ],
            }
        ],
    }
    yaml_path = fs_root / "upload.yaml"
    yaml_bytes = yaml.safe_dump(manifest, allow_unicode=True).encode("utf-8")
    yaml_path.write_bytes(yaml_bytes)

    max_binds = 0

    def track_binds(conn, cursor, statement, params, context, executemany):
        nonlocal max_binds
        if not executemany and isinstance(params, (list, tuple, dict)):
            max_binds = max(max_binds, len(params))

    unified = UnifiedSubmissions(service)
    sub_key = uid()
    event.listen(database.engine, "before_cursor_execute", track_binds)
    try:
        _, receipt = unified.submit(
            sub_key,
            AutomaticSubmission(
                manifest_path=str(yaml_path),
                asset_root=str(fs_root),
                expected_version=config_version(yaml_bytes),
            ),
        )
        assert len(receipt["task_ids"]) == 1005
        status_view = unified.status(sub_key)
        assert len(status_view.tasks) == 1005
        detail = service.batch(receipt["batch_id"])
        assert len(detail["tasks"]) == 1005
        blist = service.batch_list(limit=20)
        assert blist["items"][0]["task_count"] == 1005
        prev = service.preview(manifest["work"]["id"])
        assert len(prev["expanded"]) == 1005
        _, cancelled = service.cancel_batch(receipt["batch_id"], uid(), Empty())
        assert len(cancelled["cancelled_task_ids"]) == 1005
    finally:
        event.remove(database.engine, "before_cursor_execute", track_binds)

    # 任何单条 SQL 的绑定参数数均不得超过 950（每批分片上限 900 + 少量固定条件参数）
    assert max_binds <= 950, f"single SQL had {max_binds} bind parameters!"


def test_cascade_block_dependents_batches_by_tree_depth(database, service, tmp_path):
    import yaml

    configure_stub_engines(database, tmp_path)
    with database.transaction() as conn:
        conn.execute(
            insert(db.accounts).values(
                id=uid(),
                platform="baidu",
                reference="acc-baidu-cascade",
                display_name="BaiduCascade",
                concurrency_limit=1,
                remote_user_id="303030",
                credential_reference="cred-cascade",
                enabled=True,
            )
        )
    fs_root = tmp_path / "fs_cascade"
    dirs = [{"id": "d-root", "relative_path": "root"}]
    files = []
    unit_files = []
    # 3 层宽树：1 根 -> 10 中间层 -> 20 叶子目录 + 20 文件
    for i in range(10):
        (fs_root / f"root/m{i}").mkdir(parents=True)
        dirs.append({"id": f"d-m{i}", "relative_path": f"root/m{i}"})
        for j in range(2):
            leaf_dir = f"root/m{i}/l{j}"
            (fs_root / leaf_dir).mkdir(parents=True)
            dirs.append({"id": f"d-m{i}-l{j}", "relative_path": leaf_dir})
            rel = f"{leaf_dir}/item.bin"
            (fs_root / rel).write_bytes(b"k")
            fid = f"f-{i}-{j}"
            files.append({"id": fid, "path": rel})
            unit_files.append({"asset": fid, "relative_path": rel})
    manifest = {
        "version": 2,
        "work": {"id": uid(), "ready": True, "title": "级联分批测试"},
        "assets": {"files": files},
        "upload_units": [
            {
                "id": "u-cas",
                "mode": "file_set",
                "directories": dirs,
                "files": unit_files,
                "targets": [
                    {
                        "platform": "baidu",
                        "account": "acc-baidu-cascade",
                        "enabled": True,
                        "options": {"remote_directory": "/cas", "conflict_policy": "fail"},
                    }
                ],
            }
        ],
    }
    (fs_root / "upload.yaml").write_text(
        yaml.safe_dump(manifest, allow_unicode=True), encoding="utf-8"
    )
    service.registration(uid(), Registration(directory=str(fs_root), manifest=manifest))
    _, sub = service.submit(manifest["work"]["id"], uid(), Submission())
    target_root_op_id = sub["directory_operations"][0]["directory_operation_id"]

    # 按层 IN 查询：仅需 4 层遍历（8 次 SELECT 找子节点），远少于逐父节点 32*2=64 次 SELECT
    tree_selects = 0

    def count_tree_selects(conn, cursor, statement, params, context, executemany):
        nonlocal tree_selects
        if statement.lstrip().upper().startswith("SELECT") and (
            "parent_operation_id" in statement or "parent_directory_operation_id" in statement
        ):
            tree_selects += 1

    event.listen(database.engine, "before_cursor_execute", count_tree_selects)
    try:
        with database.transaction() as conn:
            cascade_block_dependents(conn, target_root_op_id, "parent_directory_failed", now())
    finally:
        event.remove(database.engine, "before_cursor_execute", count_tree_selects)

    assert tree_selects <= 10, f"expected level-wise selects <= 10, got {tree_selects}"
    with database.read() as conn:
        blocked_dirs = conn.scalars(
            select(db.directory_operations.c.id).where(
                db.directory_operations.c.status == "BLOCKED"
            )
        ).all()
        blocked_tasks = conn.scalars(
            select(db.tasks.c.id).where(db.tasks.c.status == "BLOCKED")
        ).all()
    assert len(blocked_dirs) == 31 and len(blocked_tasks) == 20


def test_scheduler_dispatch_preloads_done_dirs_and_bulk_inserts_run_tasks(
    database, service, clock, work_factory, tmp_path
):
    parent = tmp_path / "sched_bulk_parent"
    parent.mkdir()
    for i in range(6):
        work_factory(directory=parent / f"work-{i}", independent=True)
    _, sched = ScheduleService(service).create(
        uid(),
        ScheduleRequest(
            parent_directory=str(parent),
            kind="daily",
            local_time="00:00:01",
            timezone="UTC",
        ),
    )
    clock.value = sched["next_fire_at"] + 1
    scheduler = Scheduler(service, "bulk-dispatcher")

    run_work_selects = 0
    run_task_inserts = 0

    def spy(conn, cursor, statement, params, context, executemany):
        nonlocal run_work_selects, run_task_inserts
        upper = statement.lstrip().upper()
        if (
            upper.startswith("SELECT")
            and "FROM SCHEDULE_RUN_WORKS" in upper
            and "STATUS" not in upper
        ):
            run_work_selects += 1
        elif upper.startswith("INSERT INTO SCHEDULE_RUN_TASKS"):
            run_task_inserts += 1

    event.listen(database.engine, "before_cursor_execute", spy)
    try:
        run = scheduler.tick()
    finally:
        event.remove(database.engine, "before_cursor_execute", spy)

    assert run is not None
    # 6 个作品目录只在循环前查一次 schedule_run_works，而非每目录查一次
    assert run_work_selects == 1, run_work_selects
    # 每个 independent 作品含 2 个任务，单次批量 executemany 插入（6 次而非 12 次）
    assert run_task_inserts == 6, run_task_inserts
