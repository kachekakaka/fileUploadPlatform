"""第 3 批（DESIGN-B3-SCHEMA-V7）集成测试：Schema v7 索引、删 5 张无读表、SSE 纯只读、leases 整数主键、workers 治理及 v6/v5 升版回退。"""

from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import socket
import sqlite3
import sys
from threading import Thread
import threading
import time

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlalchemy import event, insert, select, text
import uvicorn
import yaml

from upload_platform.adapters.baidu.config import BaiduEngineConfig
from upload_platform.api.app import create_app
from upload_platform.application import submissions
from upload_platform.application.accounts import Accounts
from upload_platform.application.contracts import Empty, ScheduleRequest
from upload_platform.application.dashboard import Dashboard
from upload_platform.application.login_sessions import LoginSessions
from upload_platform.application.service import Service, cascade_block_dependents
from upload_platform.config import Config
from upload_platform.domain.core import Problem, now, uid
from upload_platform.execution.leases import ExecutionStore
from upload_platform.infrastructure import database as db
from upload_platform.portable import Portable, existing_deployment
from upload_platform.scheduling.runtime import ScheduleService, Scheduler


SCHEMA_V5_SQL = Path(__file__).parents[1] / "fixtures" / "schema-v5.sql"
SCHEMA_V6_SQL = Path(__file__).parents[1] / "fixtures" / "schema-v6.sql"


def _make_baidu(tmp_path: Path) -> BaiduEngineConfig:
    caps = tmp_path / "baidu_caps.json"
    caps.write_text(
        json.dumps(
            {
                "protocol_version": 1,
                "engine_build_id": "bdu-v7-test",
                "chunk_concurrency": 1,
                "supervised_exec": True,
                "implemented_empty_dir": True,
                "implemented_zero_byte": True,
                "implemented_conflict_fail": True,
                "fixture_mode": True,
            }
        ),
        encoding="utf-8",
    )
    return BaiduEngineConfig(
        Path(sys.executable), "bdu-v7-test", tmp_path / "bdu-state", caps, True, ()
    )


def test_schema_v7_tables_indexes_leases_int_pk_and_query_plans(config, tmp_path, clock):
    cfg = replace(config, baidu=_make_baidu(tmp_path))
    database = db.Database(cfg)
    database.initialize()
    try:
        assert db.SCHEMA_VERSION == 7
        with database.read() as conn:
            tables = {
                row[0]
                for row in conn.execute(
                    text(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                    )
                )
            }
            for dropped in (
                "upload_drafts",
                "outbox_events",
                "assets",
                "upload_unit_assets",
                "task_assets",
            ):
                assert dropped not in tables
            assert "upload_units" in tables and "upload_targets" in tables

            lease_cols = {
                row[1]: {"type": row[2].upper(), "pk": row[5]}
                for row in conn.execute(text("PRAGMA table_info(leases)"))
            }
            assert lease_cols["id"] == {"type": "INTEGER", "pk": 1}
            lease_indexes = {
                row[0]
                for row in conn.execute(
                    text("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='leases'")
                )
            }
            assert "sqlite_autoindex_leases_1" not in lease_indexes

        # 造最小真实数据并核对全部热点查询命中索引
        with database.transaction() as conn:
            conn.execute(
                insert(db.accounts).values(
                    id=uid(),
                    platform="baidu",
                    reference="acc-v7",
                    display_name="BaiduV7",
                    concurrency_limit=1,
                    remote_user_id="102030",
                    credential_reference="cred-v7",
                    enabled=True,
                )
            )
        service = Service(database, clock)
        unified = submissions.UnifiedSubmissions(service)
        fs_dir = tmp_path / "fs_v7"
        fs_dir.mkdir()
        yaml_path = fs_dir / "upload.yaml"
        raw = yaml.safe_dump(
            {
                "version": 2,
                "work": {"id": uid(), "ready": True, "title": "v7索引测试"},
                "assets": {"files": [{"id": "f1", "path": "sub/a.bin"}]},
                "upload_units": [
                    {
                        "id": "u1",
                        "mode": "file_set",
                        "directories": [{"id": "d1", "relative_path": "sub"}],
                        "files": [{"asset": "f1", "relative_path": "sub/a.bin"}],
                        "targets": [
                            {
                                "platform": "baidu",
                                "account": "acc-v7",
                                "enabled": True,
                                "options": {"remote_directory": "/v7", "conflict_policy": "fail"},
                            }
                        ],
                    }
                ],
            },
            allow_unicode=True,
            sort_keys=False,
        ).encode("utf-8")
        yaml_path.write_bytes(raw)
        _, receipt = unified.submit(
            uid(),
            submissions.AutomaticSubmission(
                manifest_path=str(yaml_path),
                asset_root=str(fs_dir),
                expected_version=submissions.version(raw),
                assets_verified=True,
            ),
        )
        # 先推进时钟物化定时轮次，再领取目录尝试，保证后续 owned_directory 校验处于租期内
        sched_dir = tmp_path / "sched_parent"
        sched_dir.mkdir()
        sched_svc = ScheduleService(service)
        _, sched1 = sched_svc.create(
            uid(),
            ScheduleRequest(
                parent_directory=str(sched_dir),
                kind="daily",
                local_time="09:00:00",
                timezone="Asia/Shanghai",
                enabled=True,
            ),
        )
        _, sched2 = sched_svc.create(
            uid(),
            ScheduleRequest(
                parent_directory=str(sched_dir),
                kind="daily",
                local_time="10:00:00",
                timezone="Asia/Shanghai",
                enabled=True,
            ),
        )
        scheduler = Scheduler(service, "v7-owner")
        clock.value += 86400
        scheduler.evaluate()

        store = ExecutionStore(database, clock=clock)
        store.register()
        attempt = store.claim_directory()
        assert attempt is not None

        with database.read() as conn:
            lease_row = db.one(
                conn,
                select(db.leases).where(db.leases.c.directory_attempt_id == attempt["id"]),
            )
            assert lease_row is not None and type(lease_row["id"]) is int and lease_row["id"] >= 1

        # 触发真实生产入口，抓取实际执行的 SQL 并逐一用 EXPLAIN QUERY PLAN 验证索引命中

        login_sessions = LoginSessions(Accounts(service))
        dash = Dashboard(service, login_sessions)

        captured: list[tuple[str, object]] = []

        def _capture_sql(conn, cursor, statement, params, context, executemany):
            norm = " ".join(statement.strip().split())
            if norm.upper().startswith("SELECT "):
                captured.append((norm, params))

        event.listen(database.engine, "before_cursor_execute", _capture_sql)
        try:
            # 1. Dashboard.overview() -> tasks_created_id, tasks_status_created, tasks_incidents_updated
            dash.overview("0.2.0")
            # 2. Dashboard.tasks() -> tasks_created_id, tasks_work_id, tasks_status_created, tasks_account_created
            dash.tasks(20, None, "newest", None, None, None, None, None, None)
            dash.tasks(20, None, None, receipt["work_id"], None, None, None, None, None)
            dash.tasks(20, None, "newest", None, "WAITING_DEPENDENCY", None, None, None, None)
            with database.read() as conn:
                acc_row = db.one(
                    conn, select(db.accounts).where(db.accounts.c.reference == "acc-v7")
                )
            dash.tasks(20, None, "newest", None, None, acc_row["id"], None, None, None)
            # 3. Service.batch_list() & _find_reusable_batch() -> submission_batches_created_id, submission_batches_reuse
            service.batch_list(limit=20)
            with database.read() as conn:
                batch_row = db.one(conn, select(db.submission_batches))
                service._find_reusable_batch(
                    conn,
                    batch_row["work_id"],
                    batch_row["root_id"],
                    batch_row["config_version"],
                    batch_row["manifest_snapshot"],
                    batch_row["execution_type"],
                    [("directory_operation", receipt["directory_operation_ids"][0])],
                )
            # 4. ExecutionStore 队列探查、领取、租约检查与依赖唤醒/级联阻塞
            store.claim()
            store.claim_directory()
            store.has_due_recovery(directory=False)
            store.has_due_recovery(directory=True)
            with database.read() as conn:
                store.owned_directory(conn, attempt)
                # 验证 cascade_block_dependents / _promote_dependents 实际生成的依赖查询（空结果不改状态）
                cascade_block_dependents(conn, "nonexistent-parent-dir", "parent_failed", clock())
                store._promote_dependents(conn, "nonexistent-parent-dir", clock())
            # 5. ScheduleService.with_recent_runs() & Scheduler.claim_run()
            sched_svc.with_recent_runs([sched1, sched2])
            scheduler.claim_run()
        finally:
            event.remove(database.engine, "before_cursor_execute", _capture_sql)

        with database.read() as conn:
            # 汇总每条被捕获生产 SQL 的真实 EXPLAIN QUERY PLAN
            plans_by_index: dict[str, list[tuple[str, list[str]]]] = {}
            raw_conn = conn.connection.driver_connection
            for sql, params in captured:
                plan = [
                    r[-1]
                    for r in raw_conn.execute(
                        "EXPLAIN QUERY PLAN " + sql,
                        params if isinstance(params, (list, tuple, dict)) else (),
                    ).fetchall()
                ]
                for line in plan:
                    for marker in ("USING INDEX ", "USING COVERING INDEX "):
                        if marker in line:
                            idx_name = line.split(marker, 1)[1].split()[0]
                            plans_by_index.setdefault(idx_name, []).append((sql, plan))

            # 15 个在当前生产代码有直接消费者的热点索引必须全部在真实生产 SQL 中命中
            no_temp_sort_required = {
                "tasks_claim_due",
                "tasks_waiting_parent",
                "tasks_created_id",
                "tasks_work_id",
                "tasks_status_created",
                "tasks_account_created",
                "tasks_incidents_updated",
                "dir_ops_claim_due",
                "dir_ops_waiting_parent",
                "submission_batches_created_id",
                "submission_batches_reuse",
                "leases_active_dir_attempt",
            }
            for idx_name in no_temp_sort_required:
                hits = plans_by_index.get(idx_name, [])
                assert hits, (
                    f"真实生产 SQL 未命中索引 {idx_name}，实际命中索引：{sorted(plans_by_index)}"
                )
                assert any(
                    not any("USE TEMP B-TREE FOR ORDER BY" in line for line in plan)
                    for _, plan in hits
                ), f"索引 {idx_name} 的生产查询仍退化为临时排序：{hits}"

            # 定时摘要窗口与活跃调度领取命中索引（允许对极小活跃集或并列行做尾部排序，但禁止全表 SCAN）
            for idx_name in ("schedule_runs_schedule_planned", "schedule_runs_active"):
                hits = plans_by_index.get(idx_name, [])
                assert hits, (
                    f"真实生产 SQL 未命中索引 {idx_name}，实际命中索引：{sorted(plans_by_index)}"
                )
                for sql, plan in hits:
                    assert not any(line.startswith("SCAN schedule_runs") for line in plan), (
                        f"{idx_name} 发生全表扫描：{sql} -> {plan}"
                    )

            # 补验任务活跃租约索引（当前示例仅领取目录尝试）及方案定义的 2 个作品维度索引
            extra_checks = {
                "leases_active_attempt": (
                    "SELECT id FROM leases WHERE attempt_id IS NOT NULL "
                    "AND attempt_id IN ('att1', 'att2') AND released_at IS NULL"
                ),
                "dir_ops_work_id": (
                    f"SELECT id FROM directory_operations WHERE work_id = '{receipt['work_id']}'"
                ),
                "upload_works_created_id": (
                    "SELECT id FROM upload_works ORDER BY created_at DESC, id DESC LIMIT 50"
                ),
            }
            for expected_idx, sql in extra_checks.items():
                plan = [r[-1] for r in conn.execute(text("EXPLAIN QUERY PLAN " + sql)).fetchall()]
                assert any(expected_idx in line for line in plan), f"{expected_idx} 未命中：{plan}"
                assert not any("USE TEMP B-TREE FOR ORDER BY" in line for line in plan), (
                    f"{expected_idx} 不应退化为临时排序：{plan}"
                )
    finally:
        database.close()


def test_sse_pure_readonly_zero_begin_immediate_and_tasks_conditional_join(config, tmp_path, clock):
    cfg = replace(config, baidu=_make_baidu(tmp_path))
    database = db.Database(cfg)
    database.initialize()
    try:
        with database.transaction() as conn:
            conn.execute(
                insert(db.accounts).values(
                    [
                        dict(
                            id=uid(),
                            platform="fake",
                            reference="acc-fake-sse",
                            display_name="FakeSSE",
                            concurrency_limit=1,
                            remote_user_id=None,
                            credential_reference=None,
                            enabled=True,
                        ),
                        dict(
                            id=uid(),
                            platform="baidu",
                            reference="acc-bdu-sse",
                            display_name="BaiduSSE",
                            concurrency_limit=1,
                            remote_user_id="405060",
                            credential_reference="cred-sse",
                            enabled=True,
                        ),
                    ]
                )
            )
        service = Service(database, clock)
        unified = submissions.UnifiedSubmissions(service)
        w_dir = tmp_path / "sse_work"
        w_dir.mkdir()
        (w_dir / "v1.mp4").write_bytes(b"v")
        y = w_dir / "upload.yaml"
        raw = yaml.safe_dump(
            {
                "version": 1,
                "work": {"id": uid(), "ready": True, "title": "SSE纯只读测试"},
                "assets": {"videos": [{"id": "v1", "path": "v1.mp4"}]},
                "upload_units": [
                    {
                        "id": "u1",
                        "mode": "independent",
                        "videos": ["v1"],
                        "targets": [
                            {"platform": "fake", "account": "acc-fake-sse", "enabled": True}
                        ],
                    }
                ],
            },
            allow_unicode=True,
            sort_keys=False,
        ).encode("utf-8")
        y.write_bytes(raw)
        _, receipt = unified.submit(
            uid(),
            submissions.AutomaticSubmission(
                manifest_path=str(y),
                asset_root=str(w_dir),
                expected_version=submissions.version(raw),
            ),
        )
        task_id = receipt["task_ids"][0]
        service.cancel(task_id, uid(), Empty())

        # 1. 验证 GET /tasks 无 platform 参数时不 JOIN upload_targets，有 platform 参数时正常筛选
        app = create_app(cfg, database, service)
        sql_log = []

        def sql_trace(conn, cursor, statement, params, context, executemany):
            if threading.current_thread().name == "baidu-jobs":
                return
            sql_log.append(" ".join(statement.strip().split()))

        with TestClient(app, base_url="http://127.0.0.1:8765") as client:
            event.listen(database.engine, "before_cursor_execute", sql_trace)
            try:
                r_all = client.get("/api/v1/tasks?limit=20")
                assert r_all.status_code == 200 and len(r_all.json()["items"]) == 1
                assert not any("upload_targets" in s.lower() for s in sql_log), sql_log

                sql_log.clear()
                r_fake = client.get("/api/v1/tasks?platform=fake")
                assert r_fake.status_code == 200 and len(r_fake.json()["items"]) == 1
                assert any("upload_targets" in s.lower() for s in sql_log), sql_log
                r_bdu = client.get("/api/v1/tasks?platform=baidu")
                assert r_bdu.status_code == 200 and r_bdu.json()["items"] == []
            finally:
                event.remove(database.engine, "before_cursor_execute", sql_trace)

        # 2. 验证 SSE 推送全过程 0 次 BEGIN IMMEDIATE 写锁，且 Last-Event-ID 正常续接
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        live_app = create_app(replace(cfg, api_url=url), database, service)
        server = uvicorn.Server(uvicorn.Config(live_app, log_level="error", proxy_headers=False))
        thread = Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
        thread.start()

        write_tx = []

        def trace_writes(conn, cursor, statement, params, context, executemany):
            if threading.current_thread().name == "baidu-jobs":
                return
            if statement.strip().upper().startswith("BEGIN IMMEDIATE"):
                write_tx.append(statement)

        try:
            deadline = time.monotonic() + 10
            while not server.started and time.monotonic() < deadline:
                time.sleep(0.02)
            assert server.started
            event.listen(database.engine, "before_cursor_execute", trace_writes)
            try:
                received = []
                with httpx.stream(
                    "GET",
                    f"{url}/api/v1/tasks/{task_id}/events/stream",
                    timeout=10,
                    trust_env=False,
                ) as resp:
                    assert resp.status_code == 200
                    for line in resp.iter_lines():
                        if line.startswith("data: "):
                            received.append(json.loads(line[6:]))
                            if len(received) >= 2:
                                break
                assert [e["sequence"] for e in received] == [1, 2]
                # 用 Last-Event-ID=1 续接，只收到 sequence=2
                resumed = []
                with httpx.stream(
                    "GET",
                    f"{url}/api/v1/tasks/{task_id}/events/stream",
                    headers={"Last-Event-ID": "1"},
                    timeout=10,
                    trust_env=False,
                ) as resp:
                    assert resp.status_code == 200
                    for line in resp.iter_lines():
                        if line.startswith("data: "):
                            resumed.append(json.loads(line[6:]))
                            break
                assert [e["sequence"] for e in resumed] == [2]
                assert write_tx == [], f"SSE 推送不应开启 BEGIN IMMEDIATE: {write_tx}"
            finally:
                event.remove(database.engine, "before_cursor_execute", trace_writes)
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            sock.close()
    finally:
        database.close()


def test_workers_lazy_prune_unreferenced_stale_rows_and_24h_health_window(config, tmp_path, clock):
    cfg = replace(config, baidu=_make_baidu(tmp_path))
    database = db.Database(cfg)
    database.initialize()
    try:
        at = clock()
        old_unreferenced = uid()
        old_task_referenced = uid()
        old_dir_referenced = uid()
        three_day_old = uid()
        recent_stopped = uid()

        with database.transaction() as conn:
            conn.execute(
                insert(db.accounts).values(
                    id=uid(),
                    platform="baidu",
                    reference="acc-wk-bdu",
                    display_name="BaiduWK",
                    concurrency_limit=1,
                    remote_user_id="667788",
                    credential_reference="cred-wk",
                    enabled=True,
                )
            )
            conn.execute(
                insert(db.workers).values(
                    [
                        dict(
                            id=old_unreferenced,
                            boot_id="b-old",
                            pid=1001,
                            heartbeat_at=at - 10 * 86400,
                            status="STOPPED",
                        ),
                        dict(
                            id=old_task_referenced,
                            boot_id="b-old",
                            pid=1002,
                            heartbeat_at=at - 10 * 86400,
                            status="STOPPED",
                        ),
                        dict(
                            id=old_dir_referenced,
                            boot_id="b-old",
                            pid=1005,
                            heartbeat_at=at - 10 * 86400,
                            status="STOPPED",
                        ),
                        dict(
                            id=three_day_old,
                            boot_id="b-mid",
                            pid=1003,
                            heartbeat_at=at - 3 * 86400,
                            status="STOPPED",
                        ),
                        dict(
                            id=recent_stopped,
                            boot_id="b-rec",
                            pid=1004,
                            heartbeat_at=at - 2 * 3600,
                            status="STOPPED",
                        ),
                    ]
                )
            )

        # 创建一个带目录和文件任务的批次，分别由 attempts 和 directory_attempts 引用 10 天前旧 Worker
        service = Service(database, clock)
        w_dir = tmp_path / "wk_work"
        w_dir.mkdir()
        y = w_dir / "upload.yaml"
        raw = yaml.safe_dump(
            {
                "version": 2,
                "work": {"id": uid(), "ready": True, "title": "Worker清理测试"},
                "assets": {"files": [{"id": "f1", "path": "sub/a.bin"}]},
                "upload_units": [
                    {
                        "id": "u1",
                        "mode": "file_set",
                        "directories": [{"id": "d1", "relative_path": "sub"}],
                        "files": [{"asset": "f1", "relative_path": "sub/a.bin"}],
                        "targets": [
                            {
                                "platform": "baidu",
                                "account": "acc-wk-bdu",
                                "enabled": True,
                                "options": {"remote_directory": "/wk", "conflict_policy": "fail"},
                            }
                        ],
                    }
                ],
            },
            allow_unicode=True,
            sort_keys=False,
        ).encode("utf-8")
        y.write_bytes(raw)
        _, receipt = submissions.UnifiedSubmissions(service).submit(
            uid(),
            submissions.AutomaticSubmission(
                manifest_path=str(y),
                asset_root=str(w_dir),
                expected_version=submissions.version(raw),
                assets_verified=True,
            ),
        )
        with database.transaction() as conn:
            conn.execute(
                insert(db.attempts).values(
                    id=uid(),
                    task_id=receipt["task_ids"][0],
                    attempt_number=1,
                    worker_id=old_task_referenced,
                    status="PERMANENT_FAILURE",
                    phase="finished",
                    execution_id=uid(),
                    fence=1,
                    execution={},
                    exit_confirmed=True,
                    host_sequence=0,
                    recovery_generation=0,
                    started_at=at - 10 * 86400,
                    heartbeat_at=at - 10 * 86400,
                    ended_at=at - 10 * 86400,
                )
            )
            conn.execute(
                insert(db.directory_attempts).values(
                    id=uid(),
                    operation_id=receipt["directory_operation_ids"][0],
                    attempt_number=1,
                    worker_id=old_dir_referenced,
                    status="PERMANENT_FAILURE",
                    phase="finished",
                    execution_id=uid(),
                    fence=1,
                    execution={},
                    exit_confirmed=True,
                    host_sequence=0,
                    recovery_generation=0,
                    started_at=at - 10 * 86400,
                    heartbeat_at=at - 10 * 86400,
                    ended_at=at - 10 * 86400,
                )
            )

        # 新 Worker 注册：写锁外只读筛选后清理 >7 天且无外键引用的 old_unreferenced，保留两类外键引用旧行
        active_store = ExecutionStore(database, clock=clock)
        active_store.register()

        with database.read() as conn:
            remaining_ids = set(conn.scalars(select(db.workers.c.id)))
        assert remaining_ids == {
            old_task_referenced,
            old_dir_referenced,
            three_day_old,
            recent_stopped,
            active_store.worker_id,
        }

        # 再次注册第二个 Worker 且已无未引用旧行时，只开启 1 次写事务（仅注册，不重复开清理写锁）
        write_tx_count = 0

        def _count_writes(conn, cursor, sql, params, context, executemany):
            nonlocal write_tx_count
            if sql.strip().upper().startswith("BEGIN IMMEDIATE"):
                write_tx_count += 1

        event.listen(database.engine, "before_cursor_execute", _count_writes)
        try:
            second_store = ExecutionStore(database, clock=clock)
            second_store.register()
        finally:
            event.remove(database.engine, "before_cursor_execute", _count_writes)
        assert write_tx_count == 1

        # /system/overview 与 /system/health 仅展示在线或近 24 小时内有过心跳的 Worker
        app = create_app(cfg, database, service)
        with TestClient(app, base_url="http://127.0.0.1:8765") as client:
            ov_workers = {
                w["id"]: w for w in client.get("/api/v1/system/overview").json()["workers"]
            }
            hl_workers = {w["id"]: w for w in client.get("/api/v1/system/health").json()["workers"]}
            expected_visible = {recent_stopped, active_store.worker_id, second_store.worker_id}
            assert set(ov_workers) == expected_visible
            assert set(hl_workers) == expected_visible
            assert ov_workers[active_store.worker_id]["active"] is True
            assert ov_workers[recent_stopped]["active"] is False
    finally:
        database.close()


def _seed_v6_database(db_path: Path, work_dir: Path) -> dict:
    deployment_id = uid()
    at = now() - 3600
    fake_acct = uid()
    baidu_acct = uid()
    root_id = uid()
    work_id = uid()
    unit_id = uid()
    target_id = uid()
    asset_id = uid()
    dir_ledger_id = uid()
    dir_op_id = uid()
    task_ledger_id = uid()
    task_id = uid()
    batch_id = uid()
    worker_id = uid()
    dir_attempt_id = uid()
    task_attempt_id = uid()
    event_dir_id = uid()
    event_task_id = uid()
    lease_uuids = [uid(), uid(), uid()]

    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(SCHEMA_V6_SQL.read_text(encoding="utf-8"))
        conn.execute(
            "INSERT INTO schema_version(id, version, deployment_id) VALUES ('core', 6, ?)",
            (deployment_id,),
        )
        conn.execute(
            "INSERT INTO accounts(id, platform, reference, display_name, concurrency_limit, remote_user_id, credential_reference, enabled, version, preferences) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (fake_acct, "fake", "fake-default", "Fake Account", 1, None, None, 1, 1, "{}"),
        )
        conn.execute(
            "INSERT INTO accounts(id, platform, reference, display_name, concurrency_limit, remote_user_id, credential_reference, enabled, version, preferences) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                baidu_acct,
                "baidu",
                "baidu:102030",
                "网盘号",
                1,
                "102030",
                "baidu-102030.json",
                1,
                1,
                "{}",
            ),
        )
        bili_acct = uid()
        conn.execute(
            "INSERT INTO accounts(id, platform, reference, display_name, concurrency_limit, remote_user_id, credential_reference, enabled, version, preferences) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                bili_acct,
                "bilibili",
                "bilibili:4242",
                "B站号",
                3,
                "4242",
                "4242-v1.json",
                1,
                1,
                "{}",
            ),
        )
        conn.execute(
            "INSERT INTO source_roots(id, directory) VALUES (?, ?)",
            (root_id, str(work_dir.resolve())),
        )
        conn.execute(
            "INSERT INTO upload_works(id, root_id, manifest, manifest_path, config_version, source, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (work_id, root_id, '{"work":{"id":"w"}}', None, "cfg-v6", None, at, at),
        )
        # 5 张将被删除表的旧数据，验证升级后安全移除且不破坏外键
        conn.execute(
            "INSERT INTO upload_drafts(id, work_id, root_id, manifest_path, config_version, manifest, source, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (uid(), work_id, root_id, "draft.yaml", "d1", "{}", None, at, at),
        )
        conn.execute(
            "INSERT INTO upload_units(id, work_id, logical_id, mode, snapshot) VALUES (?,?,?,?,?)",
            (unit_id, work_id, "u1", "file_set", "{}"),
        )
        conn.execute(
            "INSERT INTO assets(id, work_id, root_id, logical_id, relative_path, role, size, mtime_ns) VALUES (?,?,?,?,?,?,?,?)",
            (asset_id, work_id, root_id, "f1", "sub/a.bin", "files", 12, 1000),
        )
        conn.execute(
            "INSERT INTO upload_unit_assets(id, unit_id, asset_id, position) VALUES (?,?,?,?)",
            (uid(), unit_id, asset_id, 0),
        )
        conn.execute(
            "INSERT INTO upload_targets(id, unit_id, account_id, platform, enabled, options) VALUES (?,?,?,?,?,?)",
            (target_id, unit_id, baidu_acct, "baidu", 1, "{}"),
        )
        conn.execute(
            "INSERT INTO directory_ledgers(id, work_id, unit_logical_id, directory_logical_id, platform, account_id, current_operation_id, round) VALUES (?,?,?,?,?,?,?,?)",
            (dir_ledger_id, work_id, "u1", "d1", "baidu", baidu_acct, None, 1),
        )
        conn.execute(
            "INSERT INTO directory_operations(id, work_id, unit_id, target_id, ledger_id, account_id, parent_operation_id, previous_operation_id, submission_round, logical_id, remote_path, status, result_source, remote_fs_id, blocked_reason, version, snapshot, execution_type, scheduled_at, max_lateness_seconds, retry_policy, attempt_count, next_attempt_at, current_attempt_id, fence, cancel_requested_at, evidence, last_observation, created_at, updated_at, completed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                dir_op_id,
                work_id,
                unit_id,
                target_id,
                dir_ledger_id,
                baidu_acct,
                None,
                None,
                1,
                "d1",
                "/v6/sub",
                "SUCCEEDED",
                "created",
                "9001",
                None,
                2,
                "{}",
                "immediate",
                at,
                3600,
                '{"max_attempts":3,"retry_delays_seconds":[30]}',
                1,
                at,
                None,
                1,
                None,
                "{}",
                None,
                at,
                at,
                at,
            ),
        )
        conn.execute(
            "UPDATE directory_ledgers SET current_operation_id=? WHERE id=?",
            (dir_op_id, dir_ledger_id),
        )
        conn.execute(
            "INSERT INTO submission_ledger(id, work_id, unit_logical_id, mode, item_key, platform, account_id, current_task_id, round) VALUES (?,?,?,?,?,?,?,?,?)",
            (task_ledger_id, work_id, "u1", "file_set", "f1", "baidu", baidu_acct, None, 1),
        )
        conn.execute(
            "INSERT INTO tasks(id, work_id, unit_id, target_id, ledger_id, account_id, previous_task_id, parent_directory_operation_id, submission_round, status, version, snapshot, execution_type, scheduled_at, max_lateness_seconds, retry_policy, attempt_count, next_attempt_at, current_attempt_id, fence, cancel_requested_at, created_at, updated_at, completed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                task_id,
                work_id,
                unit_id,
                target_id,
                task_ledger_id,
                baidu_acct,
                None,
                dir_op_id,
                1,
                "SUCCEEDED",
                2,
                "{}",
                "immediate",
                at,
                3600,
                '{"max_attempts":3,"retry_delays_seconds":[30]}',
                1,
                at,
                None,
                1,
                None,
                at,
                at,
                at,
            ),
        )
        conn.execute(
            "UPDATE submission_ledger SET current_task_id=? WHERE id=?",
            (task_id, task_ledger_id),
        )
        conn.execute(
            "INSERT INTO task_assets(id, task_id, asset_id, position, role, video_id) VALUES (?,?,?,?,?,?)",
            (uid(), task_id, asset_id, 0, "files", None),
        )
        conn.execute(
            "INSERT INTO submission_batches(id, work_id, root_id, config_version, manifest_snapshot, source, kind, execution_type, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (batch_id, work_id, root_id, "cfg-v6", "{}", None, "file_set", "immediate", at),
        )
        conn.execute(
            "INSERT INTO batch_members(id, batch_id, member_kind, task_id, directory_operation_id, ownership, position) VALUES (?,?,?,?,?,?,?)",
            (uid(), batch_id, "directory_operation", None, dir_op_id, "owned", 0),
        )
        conn.execute(
            "INSERT INTO batch_members(id, batch_id, member_kind, task_id, directory_operation_id, ownership, position) VALUES (?,?,?,?,?,?,?)",
            (uid(), batch_id, "task", task_id, None, "owned", 1),
        )
        conn.execute(
            "INSERT INTO workers(id, boot_id, pid, heartbeat_at, status) VALUES (?,?,?,?,?)",
            (worker_id, "boot-v6", 2001, at, "STOPPED"),
        )
        conn.execute(
            "INSERT INTO directory_attempts(id, operation_id, attempt_number, worker_id, status, phase, execution_id, fence, execution, permission_at, exit_confirmed, host_sequence, result, error, recovery_owner, recovery_generation, recovery_expires, started_at, heartbeat_at, ended_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                dir_attempt_id,
                dir_op_id,
                1,
                worker_id,
                "SUCCEEDED",
                "finished",
                uid(),
                1,
                "{}",
                at,
                1,
                1,
                "{}",
                None,
                None,
                0,
                None,
                at,
                at,
                at,
            ),
        )
        conn.execute(
            "UPDATE directory_operations SET current_attempt_id=? WHERE id=?",
            (dir_attempt_id, dir_op_id),
        )
        conn.execute(
            "INSERT INTO attempts(id, task_id, attempt_number, worker_id, status, phase, execution_id, fence, execution, permission_at, handed_off_at, exit_confirmed, host_sequence, result, error, recovery_owner, recovery_generation, recovery_expires, started_at, heartbeat_at, ended_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                task_attempt_id,
                task_id,
                1,
                worker_id,
                "SUCCEEDED",
                "finished",
                uid(),
                1,
                "{}",
                at,
                None,
                1,
                1,
                "{}",
                None,
                None,
                0,
                None,
                at,
                at,
                at,
            ),
        )
        conn.execute(
            "UPDATE tasks SET current_attempt_id=? WHERE id=?",
            (task_attempt_id, task_id),
        )
        # 3 条 UUID 主键租约（目录已释放、任务已释放、历史已过期未释放），验证按序转为紧凑整数主键 1,2,3
        conn.execute(
            "INSERT INTO leases(id, scope, slot, owner_kind, attempt_id, directory_attempt_id, generation, expires_at, released_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                lease_uuids[0],
                "directory_operation:" + dir_op_id,
                0,
                "directory_operation",
                None,
                dir_attempt_id,
                1,
                at + 30,
                at + 5,
            ),
        )
        conn.execute(
            "INSERT INTO leases(id, scope, slot, owner_kind, attempt_id, directory_attempt_id, generation, expires_at, released_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                lease_uuids[1],
                "task:" + task_id,
                0,
                "task",
                task_attempt_id,
                None,
                1,
                at + 30,
                at + 10,
            ),
        )
        conn.execute(
            "INSERT INTO leases(id, scope, slot, owner_kind, attempt_id, directory_attempt_id, generation, expires_at, released_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                lease_uuids[2],
                "account:" + baidu_acct,
                0,
                "task",
                task_attempt_id,
                None,
                2,
                at + 30,
                None,
            ),
        )
        conn.execute(
            "INSERT INTO events(id, aggregate_id, sequence, task_id, attempt_id, directory_operation_id, directory_attempt_id, type, payload, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                event_dir_id,
                dir_op_id,
                1,
                None,
                None,
                dir_op_id,
                dir_attempt_id,
                "directory_operation.succeeded",
                "{}",
                at,
            ),
        )
        conn.execute(
            "INSERT INTO events(id, aggregate_id, sequence, task_id, attempt_id, directory_operation_id, directory_attempt_id, type, payload, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                event_task_id,
                task_id,
                1,
                task_id,
                task_attempt_id,
                None,
                None,
                "task.succeeded",
                "{}",
                at,
            ),
        )
        conn.execute(
            "INSERT INTO outbox_events(id, event_id, published_at) VALUES (?,?,?)",
            (uid(), event_dir_id, at),
        )
        conn.execute(
            "INSERT INTO outbox_events(id, event_id, published_at) VALUES (?,?,?)",
            (uid(), event_task_id, None),
        )
        conn.execute(
            "INSERT INTO idempotency_keys(id, scope, key, request, http_status, response) VALUES (?,?,?,?,?,?)",
            (uid(), "POST:/submissions", uid(), "{}", 201, "{}"),
        )
        conn.execute(
            "INSERT INTO receipts(id, task_id, attempt_id, source, fake, evidence, review_status, last_query_at, query_started_at, query_generation, query_error) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                uid(),
                task_id,
                task_attempt_id,
                "adapter",
                0,
                '{"remote_fs_id":"9002"}',
                None,
                at,
                None,
                0,
                None,
            ),
        )
        conn.execute(
            "INSERT INTO collection_jobs(id, task_id, account_id, name, state, aid, bvid, season_id, match_count, add_sent, error, owner, due) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                uid(),
                task_id,
                bili_acct,
                "v6历史合集",
                "joined",
                1001,
                "BV1v6",
                888,
                1,
                1,
                None,
                None,
                at,
            ),
        )
        conn.execute(
            "INSERT INTO collection_creations(id, account_id, name, season_id) VALUES (?,?,?,?)",
            (uid(), bili_acct, "v6历史合集", 888),
        )
        conn.commit()
    return {
        "deployment_id": deployment_id,
        "task_id": task_id,
        "dir_op_id": dir_op_id,
        "dir_attempt_id": dir_attempt_id,
        "batch_id": batch_id,
        "lease_uuids": lease_uuids,
    }


def test_v6_database_readonly_rejection_upgrade_interrupt_and_rollback(tmp_path):
    from upload_platform.infrastructure.migration import (
        MIGRATION_STATE_FILENAME,
        inspect_database,
        rollback_upgrade,
        upgrade_database,
    )

    data_dir = tmp_path / "v6_data"
    work_dir = tmp_path / "work_dir"
    work_dir.mkdir()
    cfg = Config(data_dir)
    seeded = _seed_v6_database(cfg.database, work_dir)
    before_bytes = cfg.database.read_bytes()

    # 1. 普通启动只读拒开 v6，不写盘不生成 WAL；portable.existing_deployment 给出清晰升级提示
    assert inspect_database(cfg.database) == {
        "status": "v6_upgradeable",
        "version": 6,
        "deployment_id": seeded["deployment_id"],
    }
    raw_db = db.Database(cfg)
    try:
        with pytest.raises(Problem) as exc:
            raw_db.initialize()
        assert exc.value.code == "unsupported_database"
    finally:
        raw_db.close()
    assert not Path(str(cfg.database) + "-wal").exists()
    assert cfg.database.read_bytes() == before_bytes

    with pytest.raises(Problem) as port_exc:
        existing_deployment(cfg.database)
    assert port_exc.value.code == "portable_database"
    assert "v6" in port_exc.value.message and "upgrade" in port_exc.value.message

    # 1b. 遗留的旧 v5->v6 升级状态文件存在时，在升 v7 前调用 rollback 必须拒阻（防止旧 v5 备份覆盖现行 v6 活库）
    legacy_v5_bkp = tmp_path / "legacy-v5.sqlite3"
    legacy_v5_bkp.write_bytes(b"placeholder")
    state_file = cfg.data_dir / MIGRATION_STATE_FILENAME
    state_file.write_text(
        json.dumps(
            {
                "upgrade_id": uid(),
                "deployment_id": seeded["deployment_id"],
                "source_version": 5,
                "target_version": 6,
                "stage": "completed",
                "backup_database": str(legacy_v5_bkp),
                "companion_backups": [],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(Problem) as legacy_rb_exc:
        rollback_upgrade(cfg, expected_deployment=seeded["deployment_id"])
    assert legacy_rb_exc.value.code == "rollback_unavailable"
    assert cfg.database.read_bytes() == before_bytes
    state_file.unlink()

    # 1c. v6 库存在活跃 RUNNING Worker 或活跃未释放目录租约时均必须阻断升级且原库字节零改动
    active_wk = uid()
    with closing(sqlite3.connect(cfg.database)) as conn:
        conn.execute(
            "INSERT INTO workers(id, boot_id, pid, heartbeat_at, status) VALUES (?,?,?,?,?)",
            (active_wk, "boot-live", 9999, now(), "RUNNING"),
        )
        conn.commit()
    with_active_wk_bytes = cfg.database.read_bytes()
    with pytest.raises(Problem) as act_wk_exc:
        upgrade_database(cfg)
    assert act_wk_exc.value.code == "migration_active_worker"
    assert cfg.database.read_bytes() == with_active_wk_bytes

    with closing(sqlite3.connect(cfg.database)) as conn:
        conn.execute("DELETE FROM workers WHERE id=?", (active_wk,))
        conn.execute(
            "INSERT INTO leases(id, scope, slot, owner_kind, attempt_id, directory_attempt_id, generation, expires_at, released_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                uid(),
                "directory_operation:" + seeded["dir_op_id"],
                0,
                "directory_operation",
                None,
                seeded["dir_attempt_id"],
                9,
                now() + 300,
                None,
            ),
        )
        conn.commit()
    with_active_dir_lease_bytes = cfg.database.read_bytes()
    with pytest.raises(Problem) as act_lease_exc:
        upgrade_database(cfg)
    assert act_lease_exc.value.code == "migration_active_worker"
    assert cfg.database.read_bytes() == with_active_dir_lease_bytes
    with closing(sqlite3.connect(cfg.database)) as conn:
        conn.execute("DELETE FROM leases WHERE generation=9")
        conn.commit()

    # 2a. 模拟 SQL COMMIT 后立即中断（after_sql_commit，状态仍为 backup_verified）→ 拒启 → 再次 upgrade 安全续尾
    with pytest.raises(RuntimeError, match="crash after sql commit"):
        upgrade_database(
            cfg,
            fault=lambda s: (
                (_ for _ in ()).throw(RuntimeError("crash after sql commit"))
                if s == "after_sql_commit"
                else None
            ),
        )
    broken_db = db.Database(cfg)
    try:
        with pytest.raises(Problem) as mid_exc:
            broken_db.initialize()
        assert mid_exc.value.code == "migration_incomplete"
    finally:
        broken_db.close()

    finished = upgrade_database(cfg)
    assert finished["status"] == "finalized"
    assert finished["deployment_id"] == seeded["deployment_id"]
    assert "v6-pre-upgrade-" in finished["backup_database"]
    assert inspect_database(cfg.database) == {
        "status": "v7_current",
        "version": 7,
        "deployment_id": seeded["deployment_id"],
    }

    # 3. 核对 v7 结构、删除 5 表、leases 转为紧凑整数主键 1,2,3 且全部 9 张业务表与回执/合集完好
    upgraded_db = db.Database(cfg)
    try:
        assert upgraded_db.initialize() == seeded["deployment_id"]
        with upgraded_db.read() as conn:
            lease_rows = db.many(conn, select(db.leases).order_by(db.leases.c.id))
            assert [r["id"] for r in lease_rows] == [1, 2, 3]
            assert [r["owner_kind"] for r in lease_rows] == [
                "directory_operation",
                "task",
                "task",
            ]
            assert lease_rows[2]["released_at"] is None
            assert len(db.many(conn, select(db.accounts))) == 3
            assert len(db.many(conn, select(db.works))) == 1
            assert len(db.many(conn, select(db.tasks))) == 1
            assert len(db.many(conn, select(db.directory_operations))) == 1
            assert len(db.many(conn, select(db.submission_batches))) == 1
            assert len(db.many(conn, select(db.idempotency))) == 1
            assert len(db.many(conn, select(db.collection_jobs))) == 1
            assert len(db.many(conn, select(db.collection_creations))) == 1
            assert len(db.many(conn, select(db.receipts))) == 1
            assert len(db.many(conn, select(db.events))) == 2
    finally:
        upgraded_db.close()

    # 4. 升级后未写入任何新数据时支持安全回退回原 v6 库
    rolled = rollback_upgrade(cfg, expected_deployment=seeded["deployment_id"])
    assert rolled["status"] == "rolled_back"
    assert inspect_database(cfg.database) == {
        "status": "v6_upgradeable",
        "version": 6,
        "deployment_id": seeded["deployment_id"],
    }
    with closing(sqlite3.connect(cfg.database)) as conn:
        restored_lease_ids = [
            row[0] for row in conn.execute("SELECT id FROM leases ORDER BY rowid").fetchall()
        ]
        assert restored_lease_ids == seeded["lease_uuids"]
        assert conn.execute("SELECT count(*) FROM outbox_events").fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM upload_drafts").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM collection_jobs").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM receipts").fetchone()[0] == 1

    # 5a. 再次升级并模拟 after_db_upgraded 中断后安全续尾
    with pytest.raises(RuntimeError, match="crash after db upgraded"):
        upgrade_database(
            cfg,
            fault=lambda s: (
                (_ for _ in ()).throw(RuntimeError("crash after db upgraded"))
                if s == "after_db_upgraded"
                else None
            ),
        )
    assert upgrade_database(cfg)["status"] == "finalized"

    # 5b. 存在未收尾的非空 WAL 侧车导致只读无法校验指纹时，rollback 必须拒阻（防止丢弃 WAL 新写入）
    wal_path = Path(str(cfg.database) + "-wal")
    shm_path = Path(str(cfg.database) + "-shm")
    wal_conn = sqlite3.connect(cfg.database)
    try:
        wal_conn.execute("PRAGMA journal_mode=WAL")
        wal_conn.execute("PRAGMA wal_autocheckpoint=0")
        wal_conn.execute("UPDATE tasks SET status='FAILED' WHERE id=?", (seeded["task_id"],))
        wal_conn.commit()
    finally:
        wal_conn.close()
    # 移除 -shm 并破坏主库可只读打开状态来复现 wal_recovery_required（如缺 shm 的非空 WAL 异常现场）
    if shm_path.exists():
        shm_path.unlink()
    wal_bytes_saved = wal_path.read_bytes() if wal_path.exists() else b""
    if not wal_bytes_saved:
        wal_path.write_bytes(b"simulated-unclean-wal-payload" * 32)
    # 若本地 SQLite 只读模式在无 shm 时仍能读出旧主库，用 monkeypatch 模拟 wal_recovery_required 校验防御分支
    from upload_platform.infrastructure import migration as mig_mod

    orig_inspect = mig_mod.inspect_database

    def _wal_inspect(path):
        if Path(path) == cfg.database:
            return {"status": "wal_recovery_required", "version": None, "deployment_id": None}
        return orig_inspect(path)

    mig_mod.inspect_database = _wal_inspect
    try:
        with pytest.raises(Problem) as wal_rb_exc:
            rollback_upgrade(cfg, expected_deployment=seeded["deployment_id"])
        assert wal_rb_exc.value.code == "migration_wal_unclean"
    finally:
        mig_mod.inspect_database = orig_inspect
    # 清理人工 WAL 文件后再按真实原地 UPDATE 验证指纹阻断回退
    if wal_bytes_saved == b"" and wal_path.exists():
        wal_path.unlink()

    # 5c. 原地 UPDATE（9 张业务表行数不变、仅指纹变化）必须被 rollback_blocked 拦下
    with closing(sqlite3.connect(cfg.database)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("UPDATE tasks SET status='FAILED' WHERE id=?", (seeded["task_id"],))
        conn.commit()
    with pytest.raises(Problem) as upd_blk_exc:
        rollback_upgrade(cfg, expected_deployment=seeded["deployment_id"])
    assert upd_blk_exc.value.code == "rollback_blocked"


def test_v6_portable_upgrade_companion_protection_and_rollback(tmp_path, monkeypatch):
    from upload_platform.infrastructure.migration import inspect_database

    data = tmp_path / "portable-v6"
    work_dir = tmp_path / "portable-work"
    work_dir.mkdir()
    seeded = _seed_v6_database(data / "core" / "core.sqlite3", work_dir)
    dep = seeded["deployment_id"]

    # 准备便携布局下的双平台引擎配置与私有凭据目录
    bili_priv = data / "bilibili-private"
    baidu_priv = data / "baidu-private"
    bili_priv.mkdir(parents=True)
    baidu_priv.mkdir(parents=True)
    (bili_priv / "4242-v1.json").write_text('{"cred":"bili-v6"}', encoding="utf-8")
    (baidu_priv / "baidu-102030.json").write_text('{"cred":"baidu-v6"}', encoding="utf-8")

    bili_exe = tmp_path / "bue.exe"
    baidu_exe = tmp_path / "bdu.exe"
    bili_exe.write_bytes(b"MZ")
    baidu_exe.write_bytes(b"MZ")
    bili_caps = tmp_path / "bue-caps.json"
    baidu_caps = tmp_path / "bdu-caps.json"
    bili_caps.write_text(
        json.dumps(
            {
                "protocol_version": 1,
                "engine_build_id": "bue-v6",
                "chunk_concurrency": 1,
                "collection": True,
                "fixture_mode": True,
            }
        ),
        encoding="utf-8",
    )
    baidu_caps.write_text(
        json.dumps(
            {
                "protocol_version": 1,
                "engine_build_id": "bdu-v6",
                "chunk_concurrency": 1,
                "supervised_exec": True,
                "implemented_empty_dir": True,
                "implemented_zero_byte": True,
                "implemented_conflict_fail": True,
                "fixture_mode": True,
            }
        ),
        encoding="utf-8",
    )
    (data / "engine.json").write_text(
        json.dumps(
            {
                "executable": str(bili_exe),
                "build_id": "bue-v6",
                "state_root": str(bili_priv),
                "capabilities_file": str(bili_caps),
            }
        ),
        encoding="utf-8",
    )
    (data / "baidu-engine.json").write_text(
        json.dumps(
            {
                "executable": str(baidu_exe),
                "build_id": "bdu-v6",
                "state_root": str(baidu_priv),
                "capabilities_file": str(baidu_caps),
            }
        ),
        encoding="utf-8",
    )

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    free_port = sock.getsockname()[1]
    sock.close()

    bundle = tmp_path / "bundle"
    bundle.mkdir()
    home = tmp_path / "home"
    manager = Portable(bundle, home, api_url=f"http://127.0.0.1:{free_port}")
    monkeypatch.setattr(manager, "bundle_engines", lambda: {"bili": "ok", "baidu": "ok"})
    monkeypatch.setattr(
        manager,
        "_write_engine_configs",
        lambda d, _info: (d / "baidu-engine.json").write_text(
            json.dumps(
                {
                    "executable": str(baidu_exe),
                    "build_id": "bdu-v7",
                    "state_root": str(baidu_priv),
                    "capabilities_file": str(baidu_caps),
                }
            ),
            encoding="utf-8",
        ),
    )

    # 1. 未升级的 v6 便携部署直接 start 被拒且原库字节零改动
    raw_before = (data / "core" / "core.sqlite3").read_bytes()
    with pytest.raises(Problem) as start_exc:
        manager.start(data_dir=data, expected_deployment=dep, worker=False)
    assert start_exc.value.code == "portable_database"
    assert "v6" in start_exc.value.message and "upgrade" in start_exc.value.message
    assert (data / "core" / "core.sqlite3").read_bytes() == raw_before

    # 2. 经便携入口 upgrade 一步升至 v7 并核对双平台凭据文件存在性
    up = manager.upgrade(data_dir=data, expected_deployment=dep)
    assert up["status"] == "upgraded"
    assert up["deployment_id"] == dep
    assert inspect_database(data / "core" / "core.sqlite3")["status"] == "v7_current"
    assert (
        json.loads((data / "baidu-engine.json").read_text(encoding="utf-8"))["build_id"] == "bdu-v7"
    )

    # 3. 篡改配套配置与私有凭据目录后执行便携 rollback，验证数据库与配套文件全部原子复原
    (baidu_priv / "baidu-102030.json").write_text('{"cred":"mutated"}', encoding="utf-8")
    (baidu_priv / "extra.tmp").write_text("junk", encoding="utf-8")
    rb = manager.rollback(data_dir=data, expected_deployment=dep)
    assert rb["status"] == "rolled_back"
    assert inspect_database(data / "core" / "core.sqlite3")["status"] == "v6_upgradeable"
    assert (
        json.loads((data / "baidu-engine.json").read_text(encoding="utf-8"))["build_id"] == "bdu-v6"
    )
    assert json.loads((baidu_priv / "baidu-102030.json").read_text(encoding="utf-8")) == {
        "cred": "baidu-v6"
    }
    assert not (baidu_priv / "extra.tmp").exists()


def test_v5_database_direct_upgrade_to_v7_and_rollback_to_v5(tmp_path):
    from upload_platform.infrastructure.migration import (
        inspect_database,
        rollback_upgrade,
        upgrade_database,
    )

    data_dir = tmp_path / "v5_data"
    work_dir = tmp_path / "v5_work"
    work_dir.mkdir()
    cfg = Config(data_dir)
    deployment_id = uid()
    at = now() - 7200
    fake_acct = uid()
    inactive_acct = uid()
    root_id = uid()
    work_id = uid()
    unit_id = uid()
    asset_id = uid()
    target_id = uid()
    ledger_id = uid()
    task_id = uid()
    worker_id = uid()
    attempt_id = uid()
    event_id = uid()
    lease_uuid = uid()

    cfg.database.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(cfg.database)) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(SCHEMA_V5_SQL.read_text(encoding="utf-8"))
        conn.execute(
            "INSERT INTO schema_version(id, version, deployment_id) VALUES ('core', 5, ?)",
            (deployment_id,),
        )
        conn.execute(
            "INSERT INTO accounts(id, platform, reference, display_name, status, concurrency_limit, remote_user_id, credential_reference, enabled, version) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (fake_acct, "fake", "fake-default", "Fake Account", "ACTIVE", 1, None, None, 1, 1),
        )
        conn.execute(
            "INSERT INTO accounts(id, platform, reference, display_name, status, concurrency_limit, remote_user_id, credential_reference, enabled, version) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (inactive_acct, "fake", "old-inactive", "旧停用", "INACTIVE", 1, None, None, 1, 1),
        )
        conn.execute(
            "INSERT INTO source_roots(id, directory) VALUES (?, ?)",
            (root_id, str(work_dir.resolve())),
        )
        conn.execute(
            "INSERT INTO upload_works(id, root_id, manifest, manifest_path, config_version, source, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (work_id, root_id, "{}", None, None, None, at, at),
        )
        conn.execute(
            "INSERT INTO upload_units(id, work_id, logical_id, mode, snapshot) VALUES (?,?,?,?,?)",
            (unit_id, work_id, "u1", "independent", "{}"),
        )
        conn.execute(
            "INSERT INTO assets(id, work_id, root_id, logical_id, relative_path, role, size, mtime_ns) VALUES (?,?,?,?,?,?,?,?)",
            (asset_id, work_id, root_id, "v1", "a.mp4", "videos", 10, 1000),
        )
        conn.execute(
            "INSERT INTO upload_unit_assets(id, unit_id, asset_id, position) VALUES (?,?,?,?)",
            (uid(), unit_id, asset_id, 0),
        )
        conn.execute(
            "INSERT INTO upload_targets(id, unit_id, account_id, platform, enabled, options) VALUES (?,?,?,?,?,?)",
            (target_id, unit_id, fake_acct, "fake", 1, "{}"),
        )
        conn.execute(
            "INSERT INTO submission_ledger(id, work_id, unit_logical_id, mode, item_key, platform, account_id, current_task_id, round) VALUES (?,?,?,?,?,?,?,?,?)",
            (ledger_id, work_id, "u1", "independent", "v1", "fake", fake_acct, None, 1),
        )
        conn.execute(
            "INSERT INTO tasks(id, work_id, unit_id, target_id, ledger_id, account_id, previous_task_id, submission_round, status, version, snapshot, execution_type, scheduled_at, max_lateness_seconds, retry_policy, attempt_count, next_attempt_at, current_attempt_id, fence, cancel_requested_at, created_at, updated_at, completed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                task_id,
                work_id,
                unit_id,
                target_id,
                ledger_id,
                fake_acct,
                None,
                1,
                "SUCCEEDED",
                2,
                "{}",
                "immediate",
                at,
                3600,
                '{"max_attempts":3,"retry_delays_seconds":[30]}',
                1,
                at,
                None,
                1,
                None,
                at,
                at,
                at,
            ),
        )
        conn.execute(
            "UPDATE submission_ledger SET current_task_id=? WHERE id=?", (task_id, ledger_id)
        )
        conn.execute(
            "INSERT INTO task_assets(id, task_id, asset_id, position, role, video_id) VALUES (?,?,?,?,?,?)",
            (uid(), task_id, asset_id, 0, "videos", "v1"),
        )
        conn.execute(
            "INSERT INTO workers(id, boot_id, pid, heartbeat_at, status) VALUES (?,?,?,?,?)",
            (worker_id, "boot-v5", 1001, at, "STOPPED"),
        )
        conn.execute(
            "INSERT INTO attempts(id, task_id, attempt_number, worker_id, status, phase, execution_id, fence, execution, permission_at, handed_off_at, exit_confirmed, host_sequence, result, error, recovery_owner, recovery_generation, recovery_expires, started_at, heartbeat_at, ended_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                attempt_id,
                task_id,
                1,
                worker_id,
                "SUCCEEDED",
                "finished",
                uid(),
                1,
                "{}",
                at,
                None,
                1,
                1,
                "{}",
                None,
                None,
                0,
                None,
                at,
                at,
                at,
            ),
        )
        conn.execute("UPDATE tasks SET current_attempt_id=? WHERE id=?", (attempt_id, task_id))
        conn.execute(
            "INSERT INTO leases(id, scope, slot, attempt_id, generation, expires_at, released_at) VALUES (?,?,?,?,?,?,?)",
            (lease_uuid, "task:" + task_id, 0, attempt_id, 1, at + 30, at + 5),
        )
        conn.execute(
            "INSERT INTO events(id, aggregate_id, sequence, task_id, attempt_id, type, payload, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (event_id, task_id, 1, task_id, attempt_id, "task.succeeded", "{}", at),
        )
        conn.execute(
            "INSERT INTO outbox_events(id, event_id, published_at) VALUES (?,?,?)",
            (uid(), event_id, at),
        )
        conn.commit()

    assert inspect_database(cfg.database) == {
        "status": "v5_upgradeable",
        "version": 5,
        "deployment_id": deployment_id,
    }
    res = upgrade_database(cfg)
    assert res["status"] == "upgraded"
    assert "v5-pre-upgrade-" in res["backup_database"]
    assert inspect_database(cfg.database) == {
        "status": "v7_current",
        "version": 7,
        "deployment_id": deployment_id,
    }
    upgraded_db = db.Database(cfg)
    try:
        assert upgraded_db.initialize() == deployment_id
        with upgraded_db.read() as conn:
            acct = db.get(conn, db.accounts, inactive_acct)
            assert acct["enabled"] is False
            lease_rows = db.many(conn, select(db.leases))
            assert len(lease_rows) == 1 and lease_rows[0]["id"] == 1
            assert lease_rows[0]["owner_kind"] == "task"
    finally:
        upgraded_db.close()

    rolled = rollback_upgrade(cfg, expected_deployment=deployment_id)
    assert rolled["status"] == "rolled_back"
    assert inspect_database(cfg.database) == {
        "status": "v5_upgradeable",
        "version": 5,
        "deployment_id": deployment_id,
    }
    with closing(sqlite3.connect(cfg.database)) as conn:
        assert conn.execute("SELECT id FROM leases").fetchone()[0] == lease_uuid
        assert conn.execute("SELECT count(*) FROM outbox_events").fetchone()[0] == 1


def test_v6_real_credentials_subdir_and_relocated_copy_drill(tmp_path, monkeypatch):
    """回归：真实两引擎 <state_root>/credentials/<ref> 布局 + 整目录复制演练时旧 engine.json/baidu-engine.json 仍指向原目录。"""
    import shutil
    import socket

    from upload_platform.infrastructure.migration import (
        inspect_database,
        rollback_upgrade,
        upgrade_database,
    )
    from upload_platform.portable import Portable

    prod_dir = tmp_path / "prod-upload-platform"
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    seeded = _seed_v6_database(prod_dir / "core" / "core.sqlite3", work_dir)
    dep = seeded["deployment_id"]

    bili_ref = "290742778-d24ad7b9-82ad-4a0d-a8a3-89c3ad722011.json"
    baidu_ref = "1516492853-e61a0c3f-5edb-48b7-b8ef-5cc0b374b91e.json"
    with closing(sqlite3.connect(prod_dir / "core" / "core.sqlite3")) as conn:
        conn.execute(
            "UPDATE accounts SET remote_user_id='290742778', reference='bilibili:290742778', credential_reference=? WHERE platform='bilibili'",
            (bili_ref,),
        )
        conn.execute(
            "UPDATE accounts SET remote_user_id='1516492853', reference='baidu:1516492853', credential_reference=? WHERE platform='baidu'",
            (baidu_ref,),
        )
        conn.commit()

    # 仅在真实引擎的 credentials 子目录放置凭据（不在 state_root 根直放）
    prod_bili_priv = prod_dir / "bilibili-private"
    prod_baidu_priv = prod_dir / "baidu-private"
    (prod_bili_priv / "credentials").mkdir(parents=True)
    (prod_baidu_priv / "credentials").mkdir(parents=True)
    (prod_bili_priv / "credentials" / bili_ref).write_text('{"bili":"real-v6"}', encoding="utf-8")
    (prod_baidu_priv / "credentials" / baidu_ref).write_text(
        '{"baidu":"real-v6"}', encoding="utf-8"
    )

    # 准备便携包目录与引擎占位文件，让 Portable._write_engine_configs 走真实代码路径（不打桩）
    bundle = tmp_path / "bundle"
    bili_eng_dir = bundle / "engines" / "bue-0.2.0-dev7"
    baidu_eng_dir = bundle / "engines" / "bdu-0.2.0"
    bili_eng_dir.mkdir(parents=True)
    baidu_eng_dir.mkdir(parents=True)
    (bili_eng_dir / "bilibili-upload-engine.exe").write_bytes(b"MZ")
    (bili_eng_dir / "capabilities.json").write_text(
        json.dumps(
            {"protocol_version": 1, "engine_build_id": "bue-0.2.0-dev7", "submit_api": "web"}
        ),
        encoding="utf-8",
    )
    (baidu_eng_dir / "baidu-upload-engine.exe").write_bytes(b"MZ")
    (baidu_eng_dir / "capabilities.json").write_text(
        json.dumps(
            {
                "protocol_version": 1,
                "engine_build_id": "bdu-0.2.0",
                "chunk_concurrency": 1,
                "implemented_conflict_fail": True,
            }
        ),
        encoding="utf-8",
    )

    # 生产目录的旧配置指向 prod_dir 自身
    (prod_dir / "engine.json").write_text(
        json.dumps(
            {
                "executable": str(bili_eng_dir / "bilibili-upload-engine.exe"),
                "build_id": "bue-0.2.0-dev7",
                "state_root": str(prod_bili_priv),
                "capabilities_file": str(bili_eng_dir / "capabilities.json"),
                "allow_self_only": True,
                "allow_hide_in_space": True,
            }
        ),
        encoding="utf-8",
    )
    (prod_dir / "baidu-engine.json").write_text(
        json.dumps(
            {
                "executable": str(baidu_eng_dir / "baidu-upload-engine.exe"),
                "build_id": "bdu-0.2.0",
                "state_root": str(prod_baidu_priv),
                "capabilities_file": str(baidu_eng_dir / "capabilities.json"),
            }
        ),
        encoding="utf-8",
    )

    # 1. 完整复制生产目录到独立演练目录，不改副本内旧 engine.json / baidu-engine.json（仍指 prod_dir）
    drill_dir = tmp_path / "v6-drill" / "upload-platform"
    shutil.copytree(prod_dir, drill_dir)

    # 复制后故意删掉生产目录的百度凭据并改动生产 B 站凭据：若副本串看或回写生产目录必暴露
    (prod_baidu_priv / "credentials" / baidu_ref).unlink()
    (prod_bili_priv / "credentials" / bili_ref).write_text(
        '{"bili":"prod-mutated"}', encoding="utf-8"
    )
    prod_bili_before = (prod_bili_priv / "credentials" / bili_ref).read_bytes()

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    free_port = sock.getsockname()[1]
    sock.close()
    manager = Portable(bundle, tmp_path / "home", api_url=f"http://127.0.0.1:{free_port}")
    monkeypatch.setattr(
        manager,
        "bundle_engines",
        lambda: {
            "release": "0.2.0-test",
            "bilibili": ("bue-0.2.0-dev7", bili_eng_dir),
            "baidu": ("bdu-0.2.0", baidu_eng_dir),
        },
    )

    # 2. 经 Portable.upgrade 升级副本：必须自动重绑 state_root 到副本自身并通过 credentials 子目录校验
    up = manager.upgrade(data_dir=drill_dir, expected_deployment=dep)
    assert up["status"] == "upgraded"
    assert up["deployment_id"] == dep
    assert inspect_database(drill_dir / "core" / "core.sqlite3")["status"] == "v7_current"

    drill_bili_cfg = json.loads((drill_dir / "engine.json").read_text(encoding="utf-8"))
    drill_baidu_cfg = json.loads((drill_dir / "baidu-engine.json").read_text(encoding="utf-8"))
    assert (
        Path(drill_bili_cfg["state_root"]).resolve() == (drill_dir / "bilibili-private").resolve()
    )
    assert Path(drill_baidu_cfg["state_root"]).resolve() == (drill_dir / "baidu-private").resolve()
    assert drill_bili_cfg["allow_hide_in_space"] is True

    # 核验 companion_backups 绝未把生产目录纳入备份（防止回退时覆盖生产目录）
    mig_state = json.loads(
        (drill_dir / "core" / "migration-state.json").read_text(encoding="utf-8")
    )
    for item in mig_state["companion_backups"]:
        assert prod_dir.resolve() not in Path(item["source"]).resolve().parents
        assert Path(item["source"]).resolve() != prod_dir.resolve()

    # 3. 篡改副本凭据后执行 rollback：仅复原副本，生产目录零改动
    (drill_dir / "baidu-private" / "credentials" / baidu_ref).write_text(
        '{"mutated":true}', encoding="utf-8"
    )
    rb = manager.rollback(data_dir=drill_dir, expected_deployment=dep)
    assert rb["status"] == "rolled_back"
    assert inspect_database(drill_dir / "core" / "core.sqlite3")["status"] == "v6_upgradeable"
    assert json.loads(
        (drill_dir / "baidu-private" / "credentials" / baidu_ref).read_text(encoding="utf-8")
    ) == {"baidu": "real-v6"}
    assert not (prod_baidu_priv / "credentials" / baidu_ref).exists()
    assert (prod_bili_priv / "credentials" / bili_ref).read_bytes() == prod_bili_before

    # 4. 不经 companion_finalizer 直接调用 upgrade_database 也应按副本本地目录校验并成功
    direct_drill = tmp_path / "direct-drill" / "upload-platform"
    shutil.copytree(drill_dir, direct_drill)
    # 清理上轮回退状态文件以模拟干净副本
    (direct_drill / "core" / "migration-state.json").unlink()
    shutil.rmtree(direct_drill / "core" / "backups")
    up_direct = upgrade_database(Config(direct_drill / "core"))
    assert up_direct["status"] == "upgraded"
    rb_direct = rollback_upgrade(Config(direct_drill / "core"), expected_deployment=dep)
    assert rb_direct["status"] == "rolled_back"

    # 5. 副本缺少百度凭据文件时应报 migration_failed 且指向副本 credentials 子目录（而非生产目录）
    missing_cred_drill = tmp_path / "missing-cred-drill" / "upload-platform"
    shutil.copytree(direct_drill, missing_cred_drill)
    (missing_cred_drill / "core" / "migration-state.json").unlink()
    shutil.rmtree(missing_cred_drill / "core" / "backups")
    (missing_cred_drill / "baidu-private" / "credentials" / baidu_ref).unlink()
    with pytest.raises(Problem) as missing_exc:
        manager.upgrade(data_dir=missing_cred_drill, expected_deployment=dep)
    assert missing_exc.value.code == "migration_failed"
    assert "credentials" in missing_exc.value.message
    assert str(missing_cred_drill / "baidu-private").lower() in missing_exc.value.message.lower()
    assert str(prod_dir).lower() not in missing_exc.value.message.lower()

    # 6. 副本漏拷贝 baidu-private（即便生产目录存在）也必须阻断升级，绝不串读生产目录
    missing_dir_drill = tmp_path / "missing-dir-drill" / "upload-platform"
    shutil.copytree(direct_drill, missing_dir_drill)
    (missing_dir_drill / "core" / "migration-state.json").unlink()
    shutil.rmtree(missing_dir_drill / "core" / "backups")
    shutil.rmtree(missing_dir_drill / "baidu-private")
    with pytest.raises(Problem) as missing_dir_exc:
        manager.upgrade(data_dir=missing_dir_drill, expected_deployment=dep)
    assert missing_dir_exc.value.code == "migration_failed"
    assert str(missing_dir_drill / "baidu-private").lower() in missing_dir_exc.value.message.lower()
    assert str(prod_dir).lower() not in missing_dir_exc.value.message.lower()

    # 7. 兼容显式相对路径 credentials/<ref> 与绝对路径；拒绝路径穿越 ../
    compat_drill = tmp_path / "compat-drill" / "upload-platform"
    shutil.copytree(direct_drill, compat_drill)
    (compat_drill / "core" / "migration-state.json").unlink()
    shutil.rmtree(compat_drill / "core" / "backups")
    abs_bili_cred = compat_drill / "bilibili-private" / "credentials" / bili_ref
    with closing(sqlite3.connect(compat_drill / "core" / "core.sqlite3")) as conn:
        conn.execute(
            "UPDATE accounts SET credential_reference=? WHERE platform='bilibili'",
            (str(abs_bili_cred),),
        )
        conn.execute(
            "UPDATE accounts SET credential_reference=? WHERE platform='baidu'",
            (f"credentials/{baidu_ref}",),
        )
        conn.commit()
    assert manager.upgrade(data_dir=compat_drill, expected_deployment=dep)["status"] == "upgraded"

    traversal_drill = tmp_path / "traversal-drill" / "upload-platform"
    shutil.copytree(direct_drill, traversal_drill)
    (traversal_drill / "core" / "migration-state.json").unlink()
    shutil.rmtree(traversal_drill / "core" / "backups")
    with closing(sqlite3.connect(traversal_drill / "core" / "core.sqlite3")) as conn:
        conn.execute(
            "UPDATE accounts SET credential_reference=? WHERE platform='baidu'",
            ("../baidu-engine.json",),
        )
        conn.commit()
    with pytest.raises(Problem) as trav_exc:
        manager.upgrade(data_dir=traversal_drill, expected_deployment=dep)
    assert trav_exc.value.code == "migration_failed"
