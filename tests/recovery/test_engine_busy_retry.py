"""Windows 引擎文件临时占用（32/33）自动重试与安全边界测试（WIN-ENGINE-BUSY-RETRY）。"""

from dataclasses import replace
import json
from pathlib import Path
import shutil
import sys

import pytest
from sqlalchemy import insert, select

from helpers.engine_isolation import lock_engine_image
from test_bilibili_runtime import setup_bilibili as setup_bilibili
from upload_platform.adapters.baidu.config import BaiduEngineConfig
from upload_platform.application.contracts import Registration, Submission
from upload_platform.application.service import Service
from upload_platform.domain.core import Problem, now, uid
from upload_platform.execution.leases import ExecutionStore
from upload_platform.execution.runtime import Supervisor
from upload_platform.infrastructure import database as db
from upload_platform.infrastructure.engine_isolation import EngineIsolation


def _copy_runnable_executable(source: Path, dest: Path) -> Path:
    """复制可执行文件、Python DLL 与 pyvenv.cfg，确保解锁后可直接启动执行。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, dest)
    for pattern in ("python*.dll", "vcruntime*.dll"):
        for dll in source.parent.glob(pattern):
            target = dest.parent / dll.name
            if not target.exists():
                shutil.copyfile(dll, target)
    (dest.parent / "pyvenv.cfg").write_text(
        f"home = {Path(sys.base_prefix)}\ninclude-system-site-packages = true\n",
        encoding="utf-8",
    )
    return dest


def _make_baidu_dir_tree(database, clock, tmp_path, *, retry_policy=None, with_isolation=False):
    exe_copy = tmp_path / "baidu-fake-image.exe"
    shutil.copyfile(sys.executable, exe_copy)
    caps = tmp_path / "baidu-caps.json"
    caps.write_text(
        json.dumps(
            {
                "protocol_version": 1,
                "engine_build_id": "bdu-busy-fixture",
                "fixture_mode": True,
                "supervised_exec": True,
                "chunk_concurrency": 1,
                "implemented_conflict_fail": True,
                "implemented_zero_byte": True,
                "implemented_empty_dir": True,
                "auth_routes": ["qr"],
                "login_interaction": {
                    "version": 1,
                    "modes": ["machine"],
                    "image_type": "image/png",
                },
            }
        ),
        encoding="utf-8",
    )
    baidu_cfg = BaiduEngineConfig(
        executable=exe_copy,
        build_id="bdu-busy-fixture",
        state_root=tmp_path / "baidu-private",
        capabilities_file=caps,
        allow_test_engine=True,
    )
    isolation = (
        EngineIsolation(uid(), {"baidu": baidu_cfg.build_id}, lambda _: None)
        if with_isolation
        else None
    )
    database.config = replace(database.config, baidu=baidu_cfg, isolation=isolation)
    account_id = uid()
    with database.transaction() as conn:
        conn.execute(
            insert(db.accounts).values(
                id=account_id,
                platform="baidu",
                reference="baidu:10086",
                display_name="baidu-busy-test",
                concurrency_limit=1,
                remote_user_id="10086",
                credential_reference="10086-v1.json",
                enabled=True,
            )
        )
    source = tmp_path / "src"
    (source / "top" / "nested").mkdir(parents=True)
    (source / "top" / "a.txt").write_bytes(b"hello")
    work_id = uid()
    manifest = {
        "version": 2,
        "work": {"id": work_id, "title": "dir-busy"},
        "assets": {"files": [{"id": "f1", "path": "top/a.txt"}]},
        "upload_units": [
            {
                "id": "u1",
                "mode": "file_set",
                "directories": [
                    {"id": "d_top", "relative_path": "top"},
                    {"id": "d_nested", "relative_path": "top/nested"},
                ],
                "files": [{"asset": "f1", "relative_path": "top/a.txt"}],
                "targets": [
                    {
                        "platform": "baidu",
                        "account": "baidu:10086",
                        "options": {"remote_directory": "/backup", "conflict_policy": "fail"},
                    }
                ],
            }
        ],
    }
    service = Service(database, clock=clock)
    service.registration(uid(), Registration(directory=str(source), manifest=manifest))
    sub = Submission(
        directory=str(source),
        manifest=manifest,
        **({"retry_policy": retry_policy} if retry_policy is not None else {}),
    )
    _, receipt = service.submit(work_id, uid(), sub)
    return service, isolation, exe_copy, receipt


def test_single_engine_busy_retries_with_5s_floor_and_respects_max_attempts_one(
    setup_bilibili, clock, tmp_path
):
    database, _, _, _, _ = setup_bilibili
    clock.value = now() + 1
    service = Service(database, clock=clock)
    # 构造一条 0 秒重试延迟的 B 站任务，验证无 isolation 时仍有 >= 5s 保底防空转。
    original = service.listing(db.tasks)["items"][0]
    work_id = original["work_id"]
    with database.transaction() as conn:
        conn.execute(
            db.tasks.update()
            .where(db.tasks.c.id == original["id"])
            .values(retry_policy={"max_attempts": 3, "retry_delays_seconds": [0, 0]})
        )
    image = _copy_runnable_executable(
        database.config.bilibili.executable, tmp_path / "single-bin" / "locked-bili.exe"
    )
    cfg = replace(
        database.config,
        bilibili=replace(database.config.bilibili, executable=image),
        isolation=None,
    )
    worker_db = db.Database(cfg)
    try:
        store = ExecutionStore(worker_db, clock=clock)
        store.register()
        attempt = store.claim()
        with lock_engine_image(image):
            Supervisor(store).execute(attempt)
        task = service.task(original["id"])
        assert task["status"] == "RETRY_WAIT"
        saved = task["attempt"]
        assert saved["status"] == "RETRYABLE_FAILURE"
        assert saved["error"] == "engine_unavailable"
        assert saved["exit_confirmed"] is True
        assert saved["execution"]["exit_proof"] == "create_process_rejected"
        assert task["next_attempt_at"] >= saved["ended_at"] + 5
        events = service.event_page(original["id"])["items"]
        assert any(
            e["payload"].get("exit_proof") == "create_process_rejected"
            and e["payload"].get("error") == "engine_unavailable"
            and e["payload"].get("winerror") == 32
            for e in events
        )
        # 未满 5 秒不可重领
        clock.value += 4
        assert store.claim() is None
        # 满 5 秒且已解锁后自动领取并成功
        clock.value += 1
        second = store.claim()
        assert second is not None and second["attempt_number"] == 2
        Supervisor(store).execute(second)
        assert service.task(original["id"])["status"] == "SUCCEEDED"

        # max_attempts=1 仍尊重用户显式关闭自动重试的设置
        reupload = service.submit(
            work_id,
            uid(),
            Submission(retry_policy={"max_attempts": 1, "retry_delays_seconds": []}),
            previous=original["id"],
        )[1]["tasks"][0]["task_id"]
        one_attempt = store.claim()
        assert one_attempt["task_id"] == reupload
        with lock_engine_image(image):
            Supervisor(store).execute(one_attempt)
        failed = service.task(reupload)
        assert failed["status"] == "FAILED"
        assert failed["attempt"]["error"] == "engine_unavailable"
    finally:
        worker_db.close()


def test_isolated_engine_busy_waits_for_probe_then_resumes_without_wasting_attempts(
    setup_bilibili, clock, tmp_path
):
    database, _, _, task_id, _ = setup_bilibili
    clock.value = now() + 1
    service = Service(database, clock=clock)
    image = _copy_runnable_executable(
        database.config.bilibili.executable, tmp_path / "isolated-bin" / "isolated-bili.exe"
    )
    engine = replace(database.config.bilibili, executable=image)
    isolation = EngineIsolation(uid(), {"bilibili": engine.build_id}, lambda _: None)
    database.config = replace(database.config, bilibili=engine, isolation=isolation)

    store = ExecutionStore(database, clock=clock)
    store.register()
    attempt = store.claim()
    with lock_engine_image(image):
        Supervisor(store).execute(attempt)
        task = service.task(task_id)
        assert task["status"] == "RETRY_WAIT"
        assert task["attempt"]["error"] == "engine_unavailable"
        # 双引擎隔离下立即就绪（next_attempt_at == ended_at），但由 isolation 拦截避免白耗重试次数
        assert task["next_attempt_at"] == task["attempt"]["ended_at"]
        assert isolation.paused() == ("bilibili",)
        clock.value += 100
        assert store.claim() is None
        assert service.task(task_id)["attempt_count"] == 1

    isolation.probe("bilibili", startup=True)
    assert not isolation.paused()
    resumed = store.claim()
    assert resumed is not None and resumed["task_id"] == task_id and resumed["attempt_number"] == 2
    Supervisor(store).execute(resumed)
    assert service.task(task_id)["status"] == "SUCCEEDED"


def test_baidu_directory_blocks_dependents_only_after_busy_retries_exhausted(
    database, clock, tmp_path
):
    service, isolation, exe_copy, receipt = _make_baidu_dir_tree(
        database,
        clock,
        tmp_path,
        retry_policy={"max_attempts": 2, "retry_delays_seconds": [0]},
        with_isolation=True,
    )
    dir_ids = [d["directory_operation_id"] for d in receipt["directory_operations"]]
    task_id = receipt["tasks"][0]["task_id"]
    store = ExecutionStore(database, clock=clock)
    store.register()

    top_attempt = store.claim_directory()
    assert top_attempt is not None
    top_dir_id = top_attempt["operation_id"]
    child_dir_id = next(d for d in dir_ids if d != top_dir_id)

    with lock_engine_image(exe_copy):
        Supervisor(store).execute_directory(top_attempt)

    top_op = service.directory_operation(top_dir_id)
    assert top_op["status"] == "RETRY_WAIT"
    assert top_op["attempt"]["status"] == "RETRYABLE_FAILURE"
    assert top_op["attempt"]["error"] == "engine_unavailable"
    assert top_op["attempt"]["execution"]["exit_proof"] == "create_process_rejected"
    assert isolation.paused() == ("baidu",)
    # 父目录仍能重试，子目录与子文件继续等待。
    assert service.directory_operation(child_dir_id)["status"] == "WAITING_DEPENDENCY"
    assert service.task(task_id)["status"] == "WAITING_DEPENDENCY"
    with database.read() as conn:
        assert not db.many(conn, select(db.leases).where(db.leases.c.released_at.is_(None)))

    # 复查恢复后，第二次启动又遇到占用。用尽尝试次数才阻塞依赖项。
    isolation.probe("baidu", startup=True)
    retry = store.claim_directory()
    assert retry["operation_id"] == top_dir_id and retry["attempt_number"] == 2
    with lock_engine_image(exe_copy):
        Supervisor(store).execute_directory(retry)
    failed = service.directory_operation(top_dir_id)
    assert failed["status"] == "FAILED" and failed["attempt"]["error"] == "engine_unavailable"
    assert service.directory_operation(child_dir_id)["status"] == "BLOCKED"
    assert service.task(task_id)["status"] == "BLOCKED"


def test_create_process_rejected_retryable_enforces_strict_safety_guards(
    setup_bilibili, database, clock, tmp_path
):
    bili_db, _, _, task_id, _ = setup_bilibili
    clock.value = now() + 1
    store = ExecutionStore(bili_db, clock=clock)
    store.register()
    attempt = store.claim()
    assert store.starting(attempt, {"adapter": "bilibili", "job_name": "Local\\Test-" + uid()})

    # 1. 非 engine_unavailable 错误码绝不允许以 create_process_rejected + retryable 收尾
    with pytest.raises(Problem) as wrong_err:
        store.finish(
            attempt,
            "retryable",
            proof="create_process_rejected",
            error="engine_launch_failed:5",
        )
    assert wrong_err.value.code == "unsafe_outcome"

    # 2. 一旦记录了进程身份（pid 存在），绝不允许再用 create_process_rejected 收尾
    store.process_identity(
        attempt,
        {
            "adapter": "bilibili",
            "job_name": "Local\\Test-" + uid(),
            "pid": 12345,
            "creation_time": "2026-12-23T00:00:00",
            "assigned": True,
        },
    )
    with pytest.raises(Problem) as with_pid:
        store.finish(
            attempt,
            "retryable",
            proof="create_process_rejected",
            error="engine_unavailable",
        )
    assert with_pid.value.code == "unsafe_outcome"

    # 3. 恢复路径（recovery=True）与已交接（handed_off_at）同样禁止使用 create_process_rejected
    with pytest.raises(Problem) as rec_rejected:
        store.finish(
            attempt,
            "retryable",
            proof="create_process_rejected",
            error="engine_unavailable",
            recovery=True,
        )
    assert rec_rejected.value.code in ("execution_fenced", "unsafe_outcome")

    # 4. 百度目录同样受 create_process_rejected 严格守卫约束
    _, _, _, _ = _make_baidu_dir_tree(database, clock, tmp_path, with_isolation=False)
    dir_store = ExecutionStore(database, clock=clock)
    dir_store.register()
    dir_attempt = dir_store.claim_directory()
    assert dir_attempt is not None
    assert dir_store.starting_directory(
        dir_attempt, {"adapter": "baidu", "owner_kind": "directory_operation"}
    )
    with pytest.raises(Problem) as dir_wrong_err:
        dir_store.finish_directory(
            dir_attempt,
            "retryable",
            proof="create_process_rejected",
            error="engine_launch_failed:5",
        )
    assert dir_wrong_err.value.code == "unsafe_outcome"
