"""本地超时放宽、崩溃 stderr 留痕、百度查回 3 次重查与全仓脱敏日志测试（Stage 2-B）。"""

from dataclasses import replace
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
import textwrap

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import insert, select, update

from conftest import save_manifest
from upload_platform.adapters.baidu.config import BaiduEngineConfig
from upload_platform.adapters.baidu.runtime import (
    BaiduInspectTimeout,
    _run_short_supervised_query,
    _synthesize_recovered_outcome,
    inspect_operation,
)
from upload_platform.api.app import create_app
from upload_platform.application.contracts import Registration, ScheduleRequest, Submission
from upload_platform.application.service import Service
from upload_platform.domain.core import Problem, uid
from upload_platform.execution.leases import ExecutionStore
from upload_platform.execution.runtime import Supervisor
from upload_platform.infrastructure import database as db
from upload_platform.infrastructure.engine_isolation import EngineBusy
from upload_platform.infrastructure.windows import JobHost, boot_id
from upload_platform.portable import (
    CHECK_IMAGE_TIMEOUT,
    DIAGNOSTICS_TIMEOUT,
    WAIT_READY_TIMEOUT,
    _check_image,
    engine_capabilities,
)
from upload_platform.scheduling.runtime import ScheduleService, Scheduler


def _copy_runnable_python(dest: Path) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    source = Path(sys.executable)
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


def test_job_host_retains_sanitized_memory_stderr_tail_and_protects_disk_log(tmp_path):
    script = tmp_path / "noisy_child.py"
    script.write_text(
        textwrap.dedent(
            """\
            import sys
            sys.stderr.write("X" * 9000 + "\\n")
            sys.stderr.write(
                "fatal Cookie: SESSDATA=SYNTHETIC_COOKIE_999; BDUSS=SYNTHETIC_BDUSS_888\\n"
                "Authorization: Bearer SYNTHETIC_JWT_777 CRASH_TAIL_MARKER\\n"
            )
            sys.stderr.flush()
            sys.exit(17)
            """
        ),
        encoding="utf-8",
    )
    stderr_log = tmp_path / "stderr.log"
    execution = {
        "boot_id": boot_id(),
        "job_name": "Local\\UploadPlatform-StderrTail-" + uid(),
        "stderr_path": str(stderr_log),
        "engine_build_id": "test-build-1",
    }
    host = JobHost(
        execution,
        lambda _: None,
        command=[sys.executable, str(script)],
        kill_on_close=True,
    )
    try:
        import time

        deadline = time.monotonic() + 10
        while not host.exited() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert host.exited()
        assert host.exit_code() == 17
        tail = host.stderr_tail(max_chars=256)
        assert "CRASH_TAIL_MARKER" in tail
        assert "<REDACTED>" in tail
        assert len(tail) <= 256
        for secret in ("SYNTHETIC_COOKIE_999", "SYNTHETIC_BDUSS_888", "SYNTHETIC_JWT_777"):
            assert secret not in tail
    finally:
        host.close()

    disk_bytes = stderr_log.read_bytes()
    assert len(disk_bytes) < 256
    assert b"SYNTHETIC_COOKIE_999" not in disk_bytes
    assert b"SYNTHETIC_BDUSS_888" not in disk_bytes
    assert b"CRASH_TAIL_MARKER" not in disk_bytes

    # 边界验证：单行超过 4 KiB 的 Cookie 跨缓冲区边界被截断时，绝不把截断后的明文尾巴泄漏出去
    long_line_script = tmp_path / "long_cookie_child.py"
    long_line_script.write_text(
        textwrap.dedent(
            """\
            import sys
            sys.stderr.write("Cookie: " + ("A" * 5000) + "SYNTHETIC_SPLIT_SECRET_999")
            sys.stderr.flush()
            sys.exit(19)
            """
        ),
        encoding="utf-8",
    )
    stderr_log2 = tmp_path / "stderr2.log"
    host2 = JobHost(
        {
            "boot_id": boot_id(),
            "job_name": "Local\\UploadPlatform-StderrSplit-" + uid(),
            "stderr_path": str(stderr_log2),
            "engine_build_id": "test-build-1",
        },
        lambda _: None,
        command=[sys.executable, str(long_line_script)],
        kill_on_close=True,
    )
    try:
        deadline = time.monotonic() + 10
        while not host2.exited() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert host2.exit_code() == 19
        tail2 = host2.stderr_tail(max_chars=256)
        assert "SYNTHETIC_SPLIT_SECRET_999" not in tail2
    finally:
        host2.close()


def test_portable_timeouts_and_check_image_stderr_logging_and_control_log(
    tmp_path, monkeypatch, caplog
):
    assert CHECK_IMAGE_TIMEOUT == 30
    assert WAIT_READY_TIMEOUT == 60
    assert DIAGNOSTICS_TIMEOUT == 5

    # 验证 _check_image 非零退出时记录脱敏 stderr 与退出码
    fake_exe = _copy_runnable_python(tmp_path / "bundle_engine" / "bilibili-upload-engine.exe")
    caps_path = fake_exe.parent / "capabilities.json"
    caps_data = {
        "protocol_version": 1,
        "engine_build_id": "bue-1.0.0",
        "platform_verification": "verified",
        "submit_api": "web",
        "upload_ready": True,
        "supports_self_only": True,
        "commands": ["login", "upload", "query"],
        "login_interaction": {
            "version": 1,
            "modes": ["terminal", "machine"],
            "image_type": "image/png",
        },
        "metadata_limits": {"part_count": 10},
    }
    caps_path.write_text(json.dumps(caps_data), encoding="utf-8")

    def fake_run_fail(*args, **kwargs):
        assert kwargs["timeout"] == 30
        assert kwargs["capture_output"] is True
        return subprocess.CompletedProcess(
            args[0],
            returncode=42,
            stdout="",
            stderr="panic SESSDATA=SECRET_CAP_COOKIE_111 engine_init_failed",
        )

    monkeypatch.setattr("upload_platform.portable.subprocess.run", fake_run_fail)
    with caplog.at_level(logging.WARNING, logger="upload_platform.portable"):
        with pytest.raises(Problem) as exc_info:
            engine_capabilities(fake_exe.parent, "bue-1.0.0")
    assert exc_info.value.code == "portable_engine"
    # 不污染 Problem.details，诊断仅挂在 diagnostic 字段与日志中
    assert exc_info.value.details == {}
    diag = getattr(exc_info.value, "diagnostic", "")
    assert "42" in diag and "engine_init_failed" in diag
    assert "SECRET_CAP_COOKIE_111" not in diag
    assert any(
        "42" in rec.message and "engine_init_failed" in rec.message for rec in caplog.records
    )
    assert all("SECRET_CAP_COOKIE_111" not in rec.message for rec in caplog.records)

    # 验证超时场景抛出 EngineBusy 并带脱敏 stderr
    caplog.clear()

    def fake_run_timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired(
            cmd=args[0],
            timeout=kwargs["timeout"],
            stderr=b"waiting_lock BDUSS=SECRET_TIMEOUT_222 still_busy",
        )

    monkeypatch.setattr("upload_platform.portable.subprocess.run", fake_run_timeout)
    with caplog.at_level(logging.WARNING, logger="upload_platform.portable"):
        with pytest.raises(EngineBusy) as busy_info:
            _check_image(fake_exe, caps_data)
    assert busy_info.value.number == 258
    assert any("still_busy" in rec.message for rec in caplog.records)
    assert all("SECRET_TIMEOUT_222" not in rec.message for rec in caplog.records)


def _setup_baidu_runtime(
    database, tmp_path, script_body: str, *, inspect_timeout=0.4, query_timeout=0.4
):
    script = tmp_path / "fake_baidu_engine.py"
    script.write_text(textwrap.dedent(script_body), encoding="utf-8")
    caps = tmp_path / "baidu-caps.json"
    caps.write_text(
        json.dumps(
            {
                "protocol_version": 1,
                "engine_build_id": "bdu-diag-fixture",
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
        executable=Path(sys.executable),
        build_id="bdu-diag-fixture",
        state_root=tmp_path / "baidu-state",
        capabilities_file=caps,
        allow_test_engine=True,
        test_arguments=(str(script),),
    )
    database.config = replace(
        database.config,
        baidu=baidu_cfg,
        baidu_inspect_timeout=inspect_timeout,
        baidu_query_timeout=query_timeout,
    )
    return baidu_cfg


def test_baidu_inspect_and_query_log_sanitized_stderr_before_cleanup(database, tmp_path, caplog):
    _setup_baidu_runtime(
        database,
        tmp_path,
        """\
        import sys, time
        sub = sys.argv[1] if len(sys.argv) > 1 else ""
        if sub == "inspect-operation":
            sys.stderr.write("inspect hang BDUSS=SECRET_INSPECT_BDUSS_1 INSPECT_HANG_MARK\\n")
            sys.stderr.flush()
            time.sleep(5)
        else:
            sys.stderr.write("query crash STOKEN=SECRET_QUERY_STOKEN_2 QUERY_CRASH_MARK\\n")
            sys.stderr.flush()
            sys.exit(9)
        """,
        inspect_timeout=1.5,
        query_timeout=2.0,
    )
    beats = {"count": 0}
    database.config = replace(database.config, heartbeat_seconds=0.25)
    with caplog.at_level(logging.WARNING, logger="upload_platform.adapters.baidu.runtime"):
        with pytest.raises(BaiduInspectTimeout):
            inspect_operation(
                database.config,
                "op-timeout-1",
                heartbeat=lambda: beats.__setitem__("count", beats["count"] + 1),
            )
    assert beats["count"] >= 2
    assert any("INSPECT_HANG_MARK" in r.message for r in caplog.records)
    assert all("SECRET_INSPECT_BDUSS_1" not in r.message for r in caplog.records)
    # 临时目录依然正常清理
    assert not list((database.config.data_dir / "queries").glob("inspect-*"))

    caplog.clear()
    account = {
        "id": uid(),
        "platform": "baidu",
        "remote_user_id": "10086",
        "credential_reference": "10086-v1.json",
        "enabled": True,
    }
    with caplog.at_level(logging.WARNING, logger="upload_platform.adapters.baidu.runtime"):
        with pytest.raises(Problem) as q_exc:
            _run_short_supervised_query(
                database.config,
                account,
                "supervised-list-dir",
                {"dir": "/", "page": 1, "page_size": 20},
            )
    assert q_exc.value.code == "remote_query_failed"
    assert any(
        "QUERY_CRASH_MARK" in r.message and "exit_code=9" in r.message for r in caplog.records
    )
    assert all("SECRET_QUERY_STOKEN_2" not in r.message for r in caplog.records)


def test_baidu_inspect_timeout_retries_up_to_three_attempts_then_uncertain(
    database, clock, tmp_path, monkeypatch
):
    baidu_cfg = _setup_baidu_runtime(
        database,
        tmp_path,
        "import sys; sys.exit(0)\n",
        inspect_timeout=0.5,
        query_timeout=1.0,
    )
    account_id = uid()
    with database.transaction() as conn:
        conn.execute(
            insert(db.accounts).values(
                id=account_id,
                platform="baidu",
                reference="baidu:10086",
                display_name="baidu-inspect",
                concurrency_limit=1,
                remote_user_id="10086",
                credential_reference="10086-v1.json",
                enabled=True,
            )
        )
    source = tmp_path / "src"
    source.mkdir()
    (source / "a.txt").write_bytes(b"abc")
    work_id = uid()
    manifest = {
        "version": 2,
        "work": {"id": work_id, "title": "inspect-retry"},
        "assets": {"files": [{"id": "f1", "path": "a.txt"}]},
        "upload_units": [
            {
                "id": "u1",
                "mode": "file_set",
                "directories": [],
                "files": [{"asset": "f1", "relative_path": "a.txt"}],
                "targets": [
                    {
                        "platform": "baidu",
                        "account": "baidu:10086",
                        "options": {"remote_directory": "/", "conflict_policy": "fail"},
                    }
                ],
            }
        ],
    }
    service = Service(database, clock=clock)
    service.registration(uid(), Registration(directory=str(source), manifest=manifest))
    task_id = service.submit(work_id, uid(), Submission(directory=str(source), manifest=manifest))[
        1
    ]["tasks"][0]["task_id"]

    store = ExecutionStore(database, clock=clock)
    store.register()
    attempt = store.claim()
    assert attempt is not None
    with database.read() as conn:
        eng_op = db.one(
            conn, select(db.engine_operations).where(db.engine_operations.c.task_id == task_id)
        )
    execution = {
        "boot_id": boot_id(),
        "job_name": "Local\\UploadPlatform-" + attempt["execution_id"],
        "result_path": str(tmp_path / "missing-result.json"),
        "stderr_path": str(tmp_path / "stderr.log"),
        "adapter": "baidu",
        "owner_kind": "task",
        "protocol_version": 1,
        "engine_build_id": baidu_cfg.build_id,
        "operation_id": eng_op["id"],
        "expected_uid": "10086",
        "remote_path": "/a.txt",
    }
    assert store.starting(attempt, execution)
    # 模拟已进入 permission_at 且进程树已退出，无 result.json 需要 inspect_operation 查回
    with database.transaction() as conn:
        conn.execute(
            update(db.attempts)
            .where(db.attempts.c.id == attempt["id"])
            .values(
                status="RUNNING",
                phase="permission_saved",
                permission_at=clock.value,
                exit_confirmed=True,
                execution={**execution, "exit_proof": "job_empty_and_host_exited"},
            )
        )
        conn.execute(update(db.tasks).where(db.tasks.c.id == task_id).values(status="RUNNING"))

    calls = {"n": 0}

    def always_timeout(cfg, op_id):
        calls["n"] += 1
        raise BaiduInspectTimeout("simulated timeout")

    monkeypatch.setattr("upload_platform.adapters.baidu.runtime.inspect_operation", always_timeout)
    supervisor = Supervisor(store)

    # 第 1 次查回超时：保留 RECOVERY_PENDING 与 2 条租约，inspect_timeout_count=1
    clock.value += database.config.lease_seconds + 1
    rec1 = store.recovery_claim()
    assert rec1 is not None
    supervisor.recover(rec1)
    t1 = service.task(task_id)
    assert calls["n"] == 1
    assert t1["status"] == "RECOVERY_PENDING"
    assert t1["attempt"]["error"] == "baidu_inspect_timeout"
    assert t1["attempt"]["execution"]["inspect_timeout_count"] == 1
    with database.read() as conn:
        active_leases = db.many(conn, select(db.leases).where(db.leases.c.released_at.is_(None)))
    assert len(active_leases) == 2

    # 第 2 次查回超时：继续保留 RECOVERY_PENDING 与租约，inspect_timeout_count=2
    clock.value += database.config.lease_seconds + 1
    assert store.has_due_recovery() is True
    rec2 = store.recovery_claim()
    assert rec2 is not None
    supervisor.recover(rec2)
    t2 = service.task(task_id)
    assert calls["n"] == 2
    assert t2["status"] == "RECOVERY_PENDING"
    assert t2["attempt"]["execution"]["inspect_timeout_count"] == 2

    # 第 3 次查回仍超时：转 UNCERTAIN 并释放租约
    clock.value += database.config.lease_seconds + 1
    rec3 = store.recovery_claim()
    assert rec3 is not None
    supervisor.recover(rec3)
    t3 = service.task(task_id)
    assert calls["n"] == 3
    assert t3["status"] == "UNCERTAIN"
    assert t3["attempt"]["error"] == "baidu_inspect_timeout"
    with database.read() as conn:
        assert not db.many(conn, select(db.leases).where(db.leases.c.released_at.is_(None)))

    # 补充验证：第 2 次重查返回有效回执时直接恢复为 recovered_succeeded
    monkeypatch.setattr(
        "upload_platform.adapters.baidu.runtime.inspect_operation",
        lambda cfg, op_id: {
            "found": True,
            "operation": {
                "state": "succeeded",
                "receipt": {"remote_fs_id": "123", "remote_path": "/a.txt"},
            },
        },
    )
    outcome, receipt, err = _synthesize_recovered_outcome(
        database.config,
        "task",
        {"cancel_requested_at": None},
        {
            "permission_at": clock.value,
            "execution": {
                "operation_id": eng_op["id"],
                "engine_build_id": baidu_cfg.build_id,
                "expected_uid": "10086",
                "remote_path": "/a.txt",
                "inspect_timeout_count": 1,
            },
        },
        None,
    )
    assert outcome == "recovered_succeeded" and receipt["remote_fs_id"] == "123" and err is None


def test_scheduler_and_api_log_sanitized_exception_details_and_tracebacks(
    database, clock, service, work_factory, tmp_path, monkeypatch, caplog
):
    # 1. Scheduler 作品派发异常：库内保持 code == RuntimeError，message 带脱敏详情，日志有脱敏堆栈
    parent = tmp_path / "sched_parent"
    work_dir, manifest = work_factory(directory=parent / "w1")
    save_manifest(work_dir, manifest)
    schedules = ScheduleService(service)
    schedules.create(
        uid(),
        ScheduleRequest(
            parent_directory=str(parent),
            kind="daily",
            local_time="00:00:00",
            timezone="UTC",
        ),
    )

    def boom_prepare(*args, **kwargs):
        raise RuntimeError("disk_boom BDUSS=SECRET_SCHED_BDUSS_333 bad_sector")

    monkeypatch.setattr(service, "prepare_work", boom_prepare)
    scheduler = Scheduler(service, "worker-diag", 30)
    clock.value += 86401
    with caplog.at_level(logging.WARNING, logger="upload_platform.scheduling.runtime"):
        scheduler.tick()
    with database.read() as conn:
        row = db.one(conn, select(db.run_works).where(db.run_works.c.status == "ERROR"))
    assert row is not None
    assert row["error"]["code"] == "RuntimeError"
    assert "bad_sector" in row["error"]["message"]
    assert "SECRET_SCHED_BDUSS_333" not in row["error"]["message"]
    assert any(
        "bad_sector" in rec.message and "boom_prepare" in rec.message for rec in caplog.records
    )
    assert all("SECRET_SCHED_BDUSS_333" not in rec.message for rec in caplog.records)

    # 2. FastAPI problem_handler 对未预期异常记录脱敏 ERROR 日志（含 request_id 与堆栈）
    app = create_app(database.config, database=database, service=service)

    def boom_work_page(*args, **kwargs):
        raise RuntimeError("api_boom Authorization: Bearer SECRET_API_JWT_444")

    monkeypatch.setattr(service, "work_page", boom_work_page)
    caplog.clear()
    with TestClient(app, raise_server_exceptions=False) as client:
        with caplog.at_level(logging.ERROR, logger="upload_platform.api.app"):
            resp = client.get("/api/v1/works", headers={"host": database.config.host})
    assert resp.status_code == 503
    body = resp.json()
    assert body["code"] == "internal_error"
    req_id = body["request_id"]
    assert any(
        req_id in rec.message and "api_boom" in rec.message and "boom_work_page" in rec.message
        for rec in caplog.records
    )
    assert all("SECRET_API_JWT_444" not in rec.message for rec in caplog.records)


def test_portable_control_writes_sanitized_diagnostic_to_control_log_only(
    tmp_path, monkeypatch, capsys
):
    from upload_platform import portable_control

    local_app_data = tmp_path / "localappdata"
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    data_dir = tmp_path / "data"
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "portable_control",
            "start",
            "--bundle",
            str(bundle),
            "--data-dir",
            str(data_dir),
            "--profile",
            "DiagCheck",
        ],
    )

    def fake_start(self, **kwargs):
        prob = Problem("portable_engine", "引擎校验失败")
        prob.diagnostic = "exit_code=7 stderr=panic BDUSS=SECRET_CTRL_BDUSS_555 bad_dll"
        raise prob

    monkeypatch.setattr("upload_platform.portable_control.Portable.start", fake_start)
    code = portable_control.main()
    assert code == 1
    out = capsys.readouterr().out.strip()
    assert "\n" not in out
    payload = json.loads(out)
    assert payload["ok"] is False and payload["code"] == "portable_engine"
    assert "conflict" not in payload and "diagnostic" not in payload
    assert "SECRET_CTRL_BDUSS_555" not in out

    control_log = Path(payload["control_log"])
    logged = json.loads(control_log.read_text(encoding="utf-8").strip().splitlines()[-1])
    assert "bad_dll" in (logged["diagnostic"] or "")
    assert "SECRET_CTRL_BDUSS_555" not in (logged["diagnostic"] or "")

    # 子进程实跑验证：引擎校验失败触发 logger.warning 时，stderr 必须保持完全为空（符合 MuMu 契约）
    bad_bundle = tmp_path / "bad_bundle"
    (bad_bundle / "engines" / "bue-1").mkdir(parents=True)
    (bad_bundle / "release.json").write_text(
        json.dumps({"release": "test-rel", "engine_build_id": "bue-1"}), encoding="utf-8"
    )
    (bad_bundle / "engines" / "bue-1" / "capabilities.json").write_text(
        '{"engine_build_id": "other"}', encoding="utf-8"
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-X",
            "utf8",
            "-m",
            "upload_platform.portable_control",
            "start",
            "--bundle",
            str(bad_bundle),
            "--data-dir",
            str(tmp_path / "bad_data"),
            "--profile",
            "DiagSilent",
        ],
        env={**os.environ, "LOCALAPPDATA": str(local_app_data)},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    assert proc.returncode == 1
    assert proc.stderr == "", proc.stderr
    sub_out = json.loads(proc.stdout.strip())
    assert sub_out["ok"] is False and sub_out["code"] == "portable_engine"
    sub_logged = json.loads(
        Path(sub_out["control_log"]).read_text(encoding="utf-8").strip().splitlines()[-1]
    )
    assert "Incompatible capability output" in (sub_logged["diagnostic"] or "")


def test_supervisor_deferred_logging_distinguishes_fenced_vs_unexpected(
    database, submit_work, monkeypatch, caplog
):
    _, _, tasks = submit_work(scenario="success")
    store = ExecutionStore(database)
    store.register()
    attempt = store.claim()

    def raise_fenced(original):
        raise Problem("execution_fenced", "执行资格已失效", 409)

    sup = Supervisor(store)
    monkeypatch.setattr(sup, "current", raise_fenced)
    with caplog.at_level(logging.WARNING, logger="upload_platform.execution.runtime"):
        sup.execute(attempt)
    assert len(caplog.records) == 1
    assert "execution_fenced" in caplog.records[0].message
    assert 'File "' not in caplog.records[0].message

    caplog.clear()

    def raise_unexpected(original):
        raise RuntimeError("boom SESSDATA=SECRET_SUP_SESS_666 unexpected_io")

    monkeypatch.setattr(sup, "current", raise_unexpected)
    with caplog.at_level(logging.WARNING, logger="upload_platform.execution.runtime"):
        sup.execute(attempt)
    assert len(caplog.records) == 1
    msg = caplog.records[0].message
    assert "unexpected_io" in msg and "raise_unexpected" in msg
    assert "SECRET_SUP_SESS_666" not in msg
