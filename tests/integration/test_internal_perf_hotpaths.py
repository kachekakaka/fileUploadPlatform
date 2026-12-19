"""第一批内部提速与去空转：后台热点索引命中、空转零写锁、Worker 连续领取、监督减负与锁回收。"""

from collections import Counter
from dataclasses import replace
import gc
import json
from pathlib import Path
import sqlite3
import sys
import threading
import time

from sqlalchemy import event, insert, select

from conftest import save_manifest
from upload_platform.adapters.bilibili.config import EngineConfig
from upload_platform.application import collections
from upload_platform.application.contracts import Empty, Registration, Submission
from upload_platform.application.remote_queries import RemoteQueries
from upload_platform.domain.core import uid
from upload_platform.execution.leases import ExecutionStore
from upload_platform.execution.runtime import Supervisor, Worker
from upload_platform.infrastructure import database as db
from upload_platform.scheduling.runtime import Scheduler


def _explain(db_path, sql, params):
    raw = sqlite3.connect(str(db_path))
    try:
        rows = raw.execute("EXPLAIN QUERY PLAN " + sql, params or ()).fetchall()
        return [row[3] for row in rows]
    finally:
        raw.close()


def _capture_selects(database, fn):
    captured = []

    def listener(conn, cursor, statement, params, context, executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            captured.append((statement, params))

    event.listen(database.engine, "before_cursor_execute", listener)
    try:
        result = fn()
    finally:
        event.remove(database.engine, "before_cursor_execute", listener)
    return result, captured


def test_hotpath_queries_hit_existing_sqlite_indexes(
    database, service, clock, submit_work, tmp_path
):
    # 1. 创建普通任务与合集待办，核对 event_page 与 confirmation_sequence 命中事件唯一复合索引
    _, _, submitted_tasks = submit_work()
    task_id = submitted_tasks[0]["task_id"]
    with database.transaction() as conn:
        conn.execute(
            insert(db.collection_jobs).values(
                id=uid(),
                task_id=task_id,
                account_id=service.task(task_id)["account_id"],
                name="测试合集",
                state="uncertain",
                add_sent=True,
                due=clock(),
            )
        )
        db.add_event(
            conn,
            task_id,
            "collection.updated",
            {"add_sent": True},
            task_id=task_id,
            at=clock(),
        )

    page, selects = _capture_selects(database, lambda: service.event_page(task_id))
    assert page["items"]
    ev_sql, ev_params = [s for s in selects if "FROM events" in s[0]][-1]
    ev_plan = _explain(database.config.database, ev_sql, ev_params)
    assert any("USING INDEX" in line and "events" in line for line in ev_plan), ev_plan
    assert not any("SCAN events" in line or "TEMP B-TREE" in line for line in ev_plan), ev_plan

    with database.read() as conn:
        seq, selects = _capture_selects(
            database, lambda: collections.confirmation_sequence(conn, task_id)
        )
    assert seq is not None
    cs_sql, cs_params = selects[-1]
    cs_plan = _explain(database.config.database, cs_sql, cs_params)
    assert not any("SCAN events" in line for line in cs_plan), cs_plan

    # 2. 创建百度目录操作，核对 directory_event_page 命中事件唯一复合索引
    from upload_platform.adapters.baidu.config import BaiduEngineConfig
    from dataclasses import replace
    import json

    baidu_dir = tmp_path / "baidu_eng"
    baidu_dir.mkdir()
    exe = baidu_dir / "baidu.exe"
    exe.write_bytes(b"MZ")
    caps = baidu_dir / "caps.json"
    caps.write_text(
        json.dumps(
            {
                "protocol_version": 1,
                "engine_build_id": "baidu-idx-build",
                "chunk_concurrency": 1,
                "supervised_exec": True,
                "implemented_empty_dir": True,
                "implemented_zero_byte": True,
                "implemented_conflict_fail": True,
            }
        ),
        encoding="utf-8",
    )
    state_root = baidu_dir / "state"
    state_root.mkdir()
    database.config = replace(
        database.config,
        baidu=BaiduEngineConfig(
            executable=exe,
            build_id="baidu-idx-build",
            state_root=state_root,
            capabilities_file=caps,
        ),
    )
    with database.transaction() as conn:
        conn.execute(
            insert(db.accounts).values(
                id=uid(),
                platform="baidu",
                reference="acc-baidu-idx",
                display_name="Baidu",
                concurrency_limit=1,
                remote_user_id="998877",
                credential_reference="cred-idx",
                enabled=True,
            )
        )
    fs_root = tmp_path / "fs_idx"
    (fs_root / "sub").mkdir(parents=True)
    manifest = {
        "version": 2,
        "work": {"id": uid(), "ready": True, "title": "目录索引测试"},
        "assets": {"files": []},
        "upload_units": [
            {
                "id": "u-dir",
                "mode": "file_set",
                "directories": [{"id": "d1", "relative_path": "sub"}],
                "files": [],
                "targets": [
                    {
                        "platform": "baidu",
                        "account": "acc-baidu-idx",
                        "enabled": True,
                        "options": {"remote_directory": "/", "conflict_policy": "fail"},
                    }
                ],
            }
        ],
    }
    service.registration(uid(), Registration(directory=str(fs_root), manifest=manifest))
    _, batch = service.submit(
        manifest["work"]["id"], uid(), Submission(directory=str(fs_root), manifest=manifest)
    )
    dir_op_id = batch["directory_operations"][0]["directory_operation_id"]

    dpage, selects = _capture_selects(database, lambda: service.directory_event_page(dir_op_id))
    assert dpage["items"]
    dev_sql, dev_params = [s for s in selects if "FROM events" in s[0]][-1]
    dev_plan = _explain(database.config.database, dev_sql, dev_params)
    assert any("USING INDEX" in line and "events" in line for line in dev_plan), dev_plan
    assert not any("SCAN events" in line or "TEMP B-TREE" in line for line in dev_plan), dev_plan

    # 3. 核对 recovery_claim 与 recovery_claim_directory 命中局部索引 one_active_*attempt
    store = ExecutionStore(database, clock=clock)
    store.register()
    att = store.claim()
    d_att = store.claim_directory()
    assert att is not None and d_att is not None

    _, selects = _capture_selects(database, store.recovery_claim)
    rc_sql, rc_params = [s for s in selects if "FROM attempts" in s[0]][-1]
    rc_plan = _explain(database.config.database, rc_sql, rc_params)
    assert any("USING INDEX one_active_attempt" in line for line in rc_plan), rc_plan
    assert not any(line.strip() == "SCAN attempts" for line in rc_plan), rc_plan

    _, selects = _capture_selects(database, store.recovery_claim_directory)
    drc_sql, drc_params = [s for s in selects if "FROM directory_attempts" in s[0]][-1]
    drc_plan = _explain(database.config.database, drc_sql, drc_params)
    assert any("USING INDEX one_active_directory_attempt" in line for line in drc_plan), drc_plan
    assert not any(line.strip() == "SCAN directory_attempts" for line in drc_plan), drc_plan


def test_idle_store_and_scheduler_acquire_zero_write_locks(database, service, clock):
    store = ExecutionStore(database, clock=clock)
    store.register()
    scheduler = Scheduler(service, store.worker_id, database.config.lease_seconds)

    writes = Counter()

    def count_writes(conn, cursor, statement, params, context, executemany):
        if statement.strip().upper() == "BEGIN IMMEDIATE":
            writes["begin_immediate"] += 1

    event.listen(database.engine, "before_cursor_execute", count_writes)
    try:
        for _ in range(10):
            assert store.recovery_claim() is None
            assert store.recovery_claim_directory() is None
            assert store.claim_directory() is None
            assert store.claim() is None
            assert scheduler.tick() is None
    finally:
        event.remove(database.engine, "before_cursor_execute", count_writes)

    assert writes["begin_immediate"] == 0


def test_worker_idle_zero_claim_write_locks_and_backoff(database):
    # 使用较长心跳周期隔离心跳写入，验证空队列期间无领取/恢复/调度写锁且空闲唤醒发生退避
    database.config = replace(
        database.config, poll_seconds=0.05, heartbeat_seconds=10.0, lease_seconds=30.0
    )
    stop = threading.Event()
    worker = Worker(database, stop=stop)

    counts = Counter()

    def listener(conn, cursor, statement, params, context, executemany):
        sql = statement.strip().upper()
        if sql == "BEGIN IMMEDIATE":
            counts["begin_immediate"] += 1
        elif sql.startswith("SELECT") and "FROM TASKS" in sql:
            counts["task_probes"] += 1

    thread = threading.Thread(target=worker.run, daemon=True)
    thread.start()
    # 等待启动注册与初始心跳完成
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with database.read() as conn:
            if conn.scalar(select(db.workers.c.id).limit(1)):
                break
        time.sleep(0.02)
    time.sleep(0.1)

    event.listen(database.engine, "before_cursor_execute", listener)
    try:
        time.sleep(0.65)
    finally:
        event.remove(database.engine, "before_cursor_execute", listener)
        stop.set()
        thread.join(timeout=5)
        assert not thread.is_alive()

    assert counts["begin_immediate"] == 0
    # 0.65s 内若无退避（固定 0.05s）约 13 次探查；退避至 0.20s 后应显著低于 9 次
    assert 2 <= counts["task_probes"] <= 7, counts


def test_worker_claims_multiple_concurrent_tasks_in_one_cycle(database, service, work_factory):
    # 把 poll_seconds 设为 1.0s：若每次循环只领取 1 个，3 个并发任务至少要跨越 2s 才能全部启动；
    # 连续领取时 3 个任务应在同一周期内（远小于 1.0s）全部领取并并发启动。
    database.config = replace(
        database.config, poll_seconds=1.0, heartbeat_seconds=2.0, lease_seconds=10.0
    )
    with database.transaction() as conn:
        conn.execute(
            db.accounts.update()
            .where(db.accounts.c.reference == "fake-default")
            .values(concurrency_limit=3)
        )
    task_ids = []
    for _ in range(3):
        directory, manifest = work_factory(duration=0.4)
        service.registration(uid(), Registration(directory=str(directory), manifest=manifest))
        _, res = service.submit(manifest["work"]["id"], uid(), Submission())
        task_ids.append(res["tasks"][0]["task_id"])

    stop = threading.Event()
    worker = Worker(database, stop=stop)
    started_at = time.monotonic()
    thread = threading.Thread(target=worker.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 5
        all_claimed_elapsed = None
        while time.monotonic() < deadline:
            with database.read() as conn:
                attempts = db.many(conn, select(db.attempts))
            if len(attempts) == 3:
                all_claimed_elapsed = time.monotonic() - started_at
                break
            time.sleep(0.02)
        assert all_claimed_elapsed is not None
        # 3 个任务应在同一轮领取，跨度远小于单次 1.0s 轮询间隔
        assert all_claimed_elapsed < 0.85, f"took {all_claimed_elapsed:.2f}s"
        with database.read() as conn:
            starts = sorted(row["started_at"] for row in db.many(conn, select(db.attempts)))
        assert starts[-1] - starts[0] < 0.5, starts
    finally:
        stop.set()
        thread.join(timeout=10)
        assert not thread.is_alive()


def test_bilibili_supervision_stops_polling_db_after_handoff(
    config, work_factory, tmp_path, monkeypatch
):
    build = "core-protocol-v1-fixture"
    caps = tmp_path / "bili_caps.json"
    caps.write_text(
        json.dumps(
            {
                "protocol_version": 1,
                "engine_build_id": build,
                "submit_api": "web",
                "upload_ready": True,
                "verified_publish_modes": ["public"],
                "metadata_limits": {
                    "title": 80,
                    "part_title": 80,
                    "description": 2000,
                    "tag": 20,
                    "tag_count": 10,
                    "part_count": 100,
                },
            }
        ),
        encoding="utf-8",
    )
    engine = EngineConfig(
        Path(sys.executable),
        build,
        tmp_path / "bili-state",
        caps,
        True,
        (str(Path(__file__).parents[1] / "helpers/bilibili_fixture.py"),),
    )
    cfg = replace(
        config,
        bilibili=engine,
        poll_seconds=0.05,
        heartbeat_seconds=10.0,
        lease_seconds=30.0,
    )
    database = db.Database(cfg)
    database.initialize()
    try:
        with database.transaction() as conn:
            conn.execute(
                insert(db.accounts).values(
                    id=uid(),
                    platform="bilibili",
                    reference="bilibili:42",
                    display_name="fixture",
                    concurrency_limit=3,
                    remote_user_id="42",
                    credential_reference="42-cred.json",
                )
            )
        from upload_platform.application.service import Service

        service = Service(database)
        gate = tmp_path / "release.gate"
        control = tmp_path / "control.json"
        control.write_text(json.dumps({"gate": str(gate)}), encoding="utf-8")
        monkeypatch.setenv("BUE_FIXTURE_CONTROL", str(control))

        directory, manifest = work_factory()
        manifest["work"]["tags"] = ["test"]
        for video in manifest["assets"]["videos"]:
            video.pop("subtitles", None)
        for unit in manifest["upload_units"]:
            unit["targets"] = [
                {
                    "platform": "bilibili",
                    "account": "bilibili:42",
                    "options": {"category_id": 171, "copyright": 1, "publish_mode": "public"},
                }
            ]
        save_manifest(directory, manifest)
        service.registration(uid(), Registration(directory=str(directory), manifest=manifest))
        task_id = service.submit(manifest["work"]["id"], uid(), Submission())[1]["tasks"][0][
            "task_id"
        ]
        store = ExecutionStore(database)
        store.register()
        attempt = store.claim()

        worker_thread = threading.Thread(
            target=Supervisor(store).execute, args=(attempt,), daemon=True
        )
        worker_thread.start()

        received = cfg.data_dir / "executions" / attempt["id"] / "fixture-received.json"
        deadline = time.monotonic() + 10
        while not received.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert received.exists()
        time.sleep(0.08)

        post_handoff_selects = []

        def listener(conn, cursor, statement, params, context, executemany):
            sql = statement.strip().upper()
            if sql.startswith("SELECT"):
                post_handoff_selects.append(sql)

        event.listen(database.engine, "before_cursor_execute", listener)
        try:
            time.sleep(0.45)
        finally:
            event.remove(database.engine, "before_cursor_execute", listener)
            gate.write_text("go", encoding="utf-8")
            worker_thread.join(timeout=10)
            assert not worker_thread.is_alive()

        assert post_handoff_selects == [], post_handoff_selects
        assert service.task(task_id)["status"] == "SUCCEEDED"
    finally:
        database.close()


def test_fake_supervision_polls_only_scalar_cancel_and_still_cancels(
    database, service, work_factory
):
    database.config = replace(
        database.config, poll_seconds=0.05, heartbeat_seconds=10.0, lease_seconds=30.0
    )
    directory, manifest = work_factory(duration=0.6)
    service.registration(uid(), Registration(directory=str(directory), manifest=manifest))
    task_id = service.submit(manifest["work"]["id"], uid(), Submission())[1]["tasks"][0]["task_id"]
    store = ExecutionStore(database)
    store.register()
    attempt = store.claim()

    loop_selects = []
    recording = threading.Event()

    def listener(conn, cursor, statement, params, context, executemany):
        if recording.is_set() and statement.lstrip().upper().startswith("SELECT"):
            loop_selects.append(" ".join(statement.strip().split()))

    event.listen(database.engine, "before_cursor_execute", listener)
    thread = threading.Thread(target=Supervisor(store).execute, args=(attempt,), daemon=True)
    thread.start()
    try:
        # 等待握手许可进入 RUNNING
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if service.task(task_id)["status"] == "RUNNING":
                break
            time.sleep(0.02)
        assert service.task(task_id)["status"] == "RUNNING"
        recording.set()
        time.sleep(0.25)
        recording.clear()
        # 在运行中发起取消，验证标量轮询能及时把取消送达宿主
        service.cancel(task_id, uid(), Empty())
        thread.join(timeout=10)
        assert not thread.is_alive()
    finally:
        event.remove(database.engine, "before_cursor_execute", listener)

    # 监督等待期间不得再整行读取 attempts 或完整 tasks.snapshot
    assert not any("FROM attempts" in sql for sql in loop_selects), loop_selects
    assert not any("tasks.snapshot" in sql for sql in loop_selects), loop_selects
    assert any("cancel_requested_at" in sql for sql in loop_selects), loop_selects
    assert service.task(task_id)["status"] == "CANCELLED"


def test_remote_queries_owner_locks_garbage_collected(service):
    rq = RemoteQueries(service)
    lock_ref = rq._owner_lock("task:ephemeral-1")
    assert "task:ephemeral-1" in rq._owner_locks
    del lock_ref
    gc.collect()
    assert "task:ephemeral-1" not in rq._owner_locks


def test_baidu_supervision_polls_only_scalar_cancel_and_cancels(config, tmp_path):
    from upload_platform.adapters.baidu.config import BaiduEngineConfig
    from upload_platform.application.service import Service

    # 最小本地模拟百度受监督引擎脚本：完成 hello -> accept -> permit -> uploading_chunks 后等待 cancel
    script = tmp_path / "baidu_cancel_fixture.py"
    script.write_text(
        "\n".join(
            [
                "import argparse, json, sys, time",
                "from pathlib import Path",
                "p = argparse.ArgumentParser()",
                "p.add_argument('cmd')",
                "p.add_argument('--identity-json')",
                "args = p.parse_args()",
                "ident = json.loads(args.identity_json)",
                "build = 'baidu-scalar-fixture'",
                "print(json.dumps({'identity': ident, 'engine_build_id': build, 'type': 'hello', 'sequence': 0, 'at': time.time()}), flush=True)",
                "acc = json.loads(sys.stdin.readline())",
                "hist = []",
                "def emit(phase, details):",
                "    msg = {'identity': ident, 'engine_build_id': build, 'type': 'progress', 'sequence': len(hist)+1, 'phase': phase, 'at': time.time(), 'details': details}",
                "    hist.append(msg)",
                "    print(json.dumps(msg), flush=True)",
                "emit('accepted', {'already_accepted': False, 'op_state': 'accepted'})",
                "perm = json.loads(sys.stdin.readline())",
                "assert perm['type'] == 'permit'",
                "emit('uploading_chunks', {'completed_chunks': 1, 'total_chunks': 4, 'file_size': 16})",
                "cancel = json.loads(sys.stdin.readline())",
                "assert cancel['type'] == 'cancel'",
                "emit('finished', {'outcome': 'cancelled', 'submission_state': 'not_submitted'})",
                "res = {'identity': ident, 'engine_build_id': build, 'type': 'result', 'sequence': len(hist)+1, 'verified_uid': ident['expected_uid'], 'outcome': 'cancelled', 'submission_state': 'not_submitted', 'error': None, 'receipt': None, 'history': hist}",
                "Path(acc['result_path']).write_text(json.dumps(res), encoding='utf-8')",
                "print(json.dumps({'identity': ident, 'engine_build_id': build, 'type': 'result', 'sequence': len(hist)+1, 'result_path': acc['result_path']}), flush=True)",
            ]
        ),
        encoding="utf-8",
    )
    build = "baidu-scalar-fixture"
    caps = tmp_path / "baidu_caps.json"
    caps.write_text(
        json.dumps(
            {
                "protocol_version": 1,
                "engine_build_id": build,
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
    engine = BaiduEngineConfig(
        Path(sys.executable),
        build,
        tmp_path / "baidu-state",
        caps,
        True,
        (str(script),),
    )
    cfg = replace(
        config,
        baidu=engine,
        poll_seconds=0.05,
        heartbeat_seconds=10.0,
        lease_seconds=30.0,
    )
    database = db.Database(cfg)
    database.initialize()
    try:
        with database.transaction() as conn:
            conn.execute(
                insert(db.accounts).values(
                    id=uid(),
                    platform="baidu",
                    reference="acc-baidu-sup",
                    display_name="BaiduSup",
                    concurrency_limit=1,
                    remote_user_id="556677",
                    credential_reference="cred-sup",
                    enabled=True,
                )
            )
        service = Service(database)
        fs_root = tmp_path / "fs_sup"
        fs_root.mkdir()
        (fs_root / "a.bin").write_bytes(b"0123456789abcdef")
        manifest = {
            "version": 2,
            "work": {"id": uid(), "ready": True, "title": "百度监督取消测试"},
            "assets": {"files": [{"id": "f1", "path": "a.bin"}]},
            "upload_units": [
                {
                    "id": "u1",
                    "mode": "file_set",
                    "directories": [],
                    "files": [{"asset": "f1", "relative_path": "a.bin"}],
                    "targets": [
                        {
                            "platform": "baidu",
                            "account": "acc-baidu-sup",
                            "enabled": True,
                            "options": {"remote_directory": "/", "conflict_policy": "fail"},
                        }
                    ],
                }
            ],
        }
        service.registration(uid(), Registration(directory=str(fs_root), manifest=manifest))
        task_id = service.submit(
            manifest["work"]["id"], uid(), Submission(directory=str(fs_root), manifest=manifest)
        )[1]["tasks"][0]["task_id"]
        store = ExecutionStore(database)
        store.register()
        attempt = store.claim()

        loop_selects = []
        recording = threading.Event()

        def listener(conn, cursor, statement, params, context, executemany):
            if recording.is_set() and statement.lstrip().upper().startswith("SELECT"):
                loop_selects.append(" ".join(statement.strip().split()))

        event.listen(database.engine, "before_cursor_execute", listener)
        thread = threading.Thread(target=Supervisor(store).execute, args=(attempt,), daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline:
                if service.task(task_id)["status"] == "RUNNING":
                    break
                time.sleep(0.02)
            assert service.task(task_id)["status"] == "RUNNING"
            time.sleep(0.08)
            recording.set()
            time.sleep(0.28)
            recording.clear()
            cancel_start = time.monotonic()
            service.cancel(task_id, uid(), Empty())
            thread.join(timeout=10)
            cancel_elapsed = time.monotonic() - cancel_start
            assert not thread.is_alive()
        finally:
            event.remove(database.engine, "before_cursor_execute", listener)

        assert not any("FROM attempts" in sql for sql in loop_selects), loop_selects
        assert not any("tasks.snapshot" in sql for sql in loop_selects), loop_selects
        assert any("cancel_requested_at" in sql for sql in loop_selects), loop_selects
        assert cancel_elapsed < 2.0, cancel_elapsed
        assert service.task(task_id)["status"] == "CANCELLED"
    finally:
        database.close()
