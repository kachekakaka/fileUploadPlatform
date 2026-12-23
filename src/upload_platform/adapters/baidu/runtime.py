"""百度网盘受监督进程桥接：两阶段受理/许可执行（文件 Task 与目录 DirectoryOperation）、崩溃查回及远端浏览查询。"""

import json
import logging
from pathlib import Path
import queue
import shutil
import time

from pydantic import ValidationError
from sqlalchemy import select

from upload_platform.adapters.baidu.protocol import (
    BaiduMessage,
    identity,
    verify_identity,
    verify_result,
)
from upload_platform.domain.core import Problem, now, uid
from upload_platform.infrastructure import database as db
from upload_platform.infrastructure.diagnostics import (
    format_exception_summary,
    log_deferred_exception,
)
from upload_platform.infrastructure.files import asset_info
from upload_platform.infrastructure.windows import (
    BadExecutableFormat,
    EngineImageBusy,
    JobHost,
    boot_id,
)

logger = logging.getLogger(__name__)
FINALIZE_PHASES = {"precreate_intent", "create_intent", "mkdir_intent"}
MAX_RESULT_BYTES = 4 * 1024 * 1024


class BaiduInspectTimeout(Exception):
    """百度引擎只读查回子进程超过本地超时阈值。"""


def _log_short_host_failure(
    action: str, host: JobHost | None, *, detail: str, extra: str = ""
) -> None:
    exit_code = host.exit_code() if host is not None else None
    tail = host.stderr_tail(max_chars=512) if host is not None else ""
    logger.warning(
        "%s失败: %s%s exit_code=%s stderr_tail=%s",
        action,
        detail,
        f" {extra}" if extra else "",
        exit_code,
        tail or "<empty>",
    )


def _read_bounded_json(result_file: Path, *, error_code: str = "invalid_result") -> dict:
    try:
        if str(result_file.resolve()).casefold() != str(result_file.absolute()).casefold():
            raise Problem("invalid_result_path", "结果路径不得重定向", 409)
        with result_file.open("rb") as source:
            content = source.read(MAX_RESULT_BYTES + 1)
        if len(content) > MAX_RESULT_BYTES:
            raise Problem(error_code, "百度引擎结果超过大小限制", 409)
        parsed = json.loads(content)
        if not isinstance(parsed, dict):
            raise ValueError("expected json object")
        return parsed
    except Problem:
        raise
    except (OSError, ValueError) as exc:
        raise Problem(error_code, "百度引擎结果文件结构无效", 409) from exc


def _has_uncleared_finalize_intent(attempt: dict) -> bool:
    observed = attempt.get("execution", {}).get("observed_events", {})
    if not isinstance(observed, dict):
        return False
    in_precreate = False
    in_commit = False
    for event in sorted(
        (
            v
            for v in observed.values()
            if isinstance(v, dict) and isinstance(v.get("sequence"), int)
        ),
        key=lambda item: item["sequence"],
    ):
        phase = event.get("phase")
        if phase == "precreate_intent":
            in_precreate = True
        elif phase == "uploading_chunks":
            in_precreate = False
        elif phase in ("create_intent", "mkdir_intent"):
            in_commit = True
    return in_precreate or in_commit


def read_baidu_result(attempt: dict, owner_kind: str) -> dict | None:
    path = attempt["execution"].get("result_path")
    if not path or not Path(path).exists():
        return None
    operation_id = attempt["execution"].get("operation_id")
    if not operation_id:
        raise Problem("invalid_result", "百度执行记录缺少 operation_id", 409)
    raw = _read_bounded_json(Path(path), error_code="invalid_result")
    try:
        return verify_result(raw, owner_kind, attempt, operation_id).model_dump()
    except (ValueError, ValidationError) as exc:
        raise Problem("invalid_result", "百度引擎结果文件结构无效", 409) from exc


def inspect_operation(config, operation_id: str, *, heartbeat=None) -> dict | None:
    """只读查回百度引擎持久化操作与断点记录（受 JobHost 约束，不修改状态、不发网络请求）。"""
    deployment = getattr(config, "baidu", None)
    if deployment is None:
        return None
    query_id = uid()
    directory = config.data_dir / "queries" / ("inspect-" + query_id)
    host = None
    try:
        directory.mkdir(parents=True, exist_ok=False)
        result_path = directory / "result.json"
        execution = {
            "boot_id": boot_id(),
            "job_name": "Local\\UploadPlatform-BaiduInspect-" + query_id,
            "result_path": str(result_path),
            "stderr_path": str(directory / "stderr.log"),
            "engine_build_id": deployment.build_id,
        }
        cmd = [
            *deployment.command,
            "inspect-operation",
            "--state-root",
            str(deployment.state_root),
            "--operation-id",
            operation_id,
            "--result-path",
            str(result_path),
        ]
        host = JobHost(
            execution, lambda _: None, command=cmd, kill_on_close=True, isolation=config.isolation
        )
        timeout = getattr(config, "baidu_inspect_timeout", 45)
        hb_interval = getattr(config, "heartbeat_seconds", 10)
        last_hb = time.monotonic()
        deadline = last_hb + timeout
        while (not host.exited() or host.active_count()) and time.monotonic() < deadline:
            if heartbeat is not None and time.monotonic() - last_hb >= hb_interval:
                heartbeat()
                last_hb = time.monotonic()
            time.sleep(0.03)
        if not host.exited() or host.active_count():
            host.stop(3)
            _log_short_host_failure(
                "百度操作状态查回",
                host,
                detail=f"超时({timeout}s)",
                extra=f"operation_id={operation_id}",
            )
            raise BaiduInspectTimeout(f"inspect_operation timed out after {timeout}s")
        if not result_path.is_file():
            _log_short_host_failure(
                "百度操作状态查回",
                host,
                detail="未生成 result.json",
                extra=f"operation_id={operation_id}",
            )
            return None
        data = _read_bounded_json(result_path, error_code="invalid_result")
        if (
            data.get("protocol_version") != 1
            or data.get("engine_build_id") != deployment.build_id
            or data.get("operation_id") != operation_id
        ):
            _log_short_host_failure(
                "百度操作状态查回",
                host,
                detail="result.json 身份不匹配",
                extra=f"operation_id={operation_id}",
            )
            return None
        return data
    except (EngineImageBusy, BaiduInspectTimeout):
        raise
    except (OSError, ValueError, BadExecutableFormat, Problem) as exc:
        if isinstance(exc, Problem) and exc.code == "execution_fenced":
            raise
        _log_short_host_failure(
            "百度操作状态查回",
            host,
            detail=format_exception_summary(exc, max_chars=240),
            extra=f"operation_id={operation_id}",
        )
        return None
    finally:
        if host is not None:
            host.close()
        shutil.rmtree(directory, ignore_errors=True)


def _run_short_supervised_query(
    config,
    account: dict,
    subcommand: str,
    request_fields: dict,
    *,
    database=None,
) -> dict:
    deployment = config.baidu
    config.require_engine("baidu")
    if deployment is None:
        raise Problem("engine_not_configured", "尚未配置百度网盘引擎", 409)
    deployment.capabilities()
    if (
        account["platform"] != "baidu"
        or not account.get("remote_user_id")
        or not account.get("credential_reference")
    ):
        raise Problem("invalid_account", "目标账号不是有效的百度网盘账号", 409)
    if not account.get("enabled", True):
        raise Problem("account_disabled", "目标百度账号已禁用", 409)
    if database is not None:
        with database.read() as conn:
            blocks = db.many(
                conn,
                select(db.account_blocks).where(db.account_blocks.c.account_id == account["id"]),
            )
        if blocks:
            reasons = sorted({b["reason"] for b in blocks})
            if "credential_invalid" in reasons:
                raise Problem("credential_invalid", "百度账号登录已失效，请重新扫码授权", 409)
            raise Problem(
                "account_blocked", "该百度账号当前正在维护或受阻，暂不可执行远端查询", 409
            )

    op_id = uid()
    directory = config.data_dir / "queries" / op_id
    host = None
    try:
        directory.mkdir(parents=True, exist_ok=False)
        result_path = directory / "result.json"
        execution = {
            "boot_id": boot_id(),
            "job_name": "Local\\UploadPlatform-BaiduQuery-" + op_id,
            "result_path": str(result_path),
            "stderr_path": str(directory / "stderr.log"),
            "engine_build_id": deployment.build_id,
        }
        host = JobHost(
            execution,
            lambda _: None,
            command=[*deployment.command, subcommand],
            kill_on_close=True,
            isolation=config.isolation,
        )
        host.send(
            {
                "protocol_version": 1,
                "operation_id": op_id,
                "state_root": str(deployment.state_root),
                "result_path": str(result_path),
                "expected_uid": account["remote_user_id"],
                "credential_reference": account["credential_reference"],
                **request_fields,
            }
        )
        timeout = getattr(config, "baidu_query_timeout", 60)
        deadline = time.monotonic() + timeout
        while (not host.exited() or host.active_count()) and time.monotonic() < deadline:
            time.sleep(0.05)
        if not host.exited() or host.active_count():
            host.stop(5)
            raise Problem("remote_query_timeout", f"百度网盘远端查询超时({timeout}s)", 503)
        if not result_path.is_file():
            raise Problem("remote_query_failed", "百度网盘远端查询未返回结果", 503)
        data = _read_bounded_json(result_path, error_code="remote_query_failed")
        if (
            data.get("protocol_version") != 1
            or data.get("operation_id") != op_id
            or data.get("engine_build_id") != deployment.build_id
        ):
            raise Problem("remote_query_failed", "百度网盘远端查询结果身份不符", 503)
        if (
            data.get("outcome") == "succeeded"
            and data.get("verified_uid") != account["remote_user_id"]
        ):
            raise Problem("remote_query_failed", "百度网盘远端查询账号 UID 不符", 503)
        return data
    except Problem as exc:
        _log_short_host_failure(
            "百度远端查询",
            host,
            detail=format_exception_summary(exc, max_chars=240),
            extra=f"subcommand={subcommand} operation_id={op_id}",
        )
        raise
    except EngineImageBusy as exc:
        raise Problem("engine_unavailable", "网盘引擎暂不可用，正在等待自动恢复", 409) from exc
    except (OSError, ValueError, BadExecutableFormat) as exc:
        _log_short_host_failure(
            "百度远端查询",
            host,
            detail=format_exception_summary(exc, max_chars=240),
            extra=f"subcommand={subcommand} operation_id={op_id}",
        )
        raise Problem("remote_query_failed", "百度网盘远端查询进程执行失败", 503) from exc
    finally:
        if host is not None:
            host.close()
        shutil.rmtree(directory, ignore_errors=True)


def list_remote_dir(
    config,
    account: dict,
    remote_dir: str = "/",
    *,
    page: int = 1,
    page_size: int = 200,
    database=None,
) -> dict:
    from upload_platform.application.contracts import normalize_baidu_remote_path

    try:
        normalized = normalize_baidu_remote_path(remote_dir)
    except ValueError as exc:
        raise Problem("invalid_path", str(exc)) from exc
    data = _run_short_supervised_query(
        config,
        account,
        "supervised-list-dir",
        {"dir": normalized, "page": page, "page_size": page_size},
        database=database,
    )
    if data.get("outcome") != "succeeded":
        code = (data.get("error") or {}).get("code") or "QUERY_FAILED"
        if code == "CREDENTIAL_INVALID" and data.get("outcome") == "failed":
            if database is not None:
                from upload_platform.application.accounts import schedule_renewal

                with database.transaction() as conn:
                    schedule_renewal(conn, account["id"], account, now())
            raise Problem("credential_invalid", "百度账号登录已失效，请重新扫码授权", 409)
        if code == "DIR_NOT_FOUND":
            raise Problem("not_found", f"远端目录不存在: {normalized}", 404)
        raise Problem("remote_query_failed", f"浏览百度网盘目录失败: {code}", 503)
    return {"dir": data["dir"], "items": data.get("items", [])}


def stat_remote_path(config, account: dict, remote_path: str, *, database=None) -> dict:
    from upload_platform.application.contracts import normalize_baidu_remote_path

    try:
        normalized = normalize_baidu_remote_path(remote_path)
    except ValueError as exc:
        raise Problem("invalid_path", str(exc)) from exc
    data = _run_short_supervised_query(
        config,
        account,
        "supervised-stat",
        {"path": normalized},
        database=database,
    )
    if data.get("outcome") != "succeeded":
        code = (data.get("error") or {}).get("code") or "QUERY_FAILED"
        if code == "CREDENTIAL_INVALID":
            raise Problem("credential_invalid", "百度账号登录已失效，请重新扫码授权", 409)
        raise Problem("remote_query_failed", f"查询百度网盘路径失败: {code}", 503)
    return {"path": data["path"], "exists": bool(data.get("exists")), "item": data.get("item")}


def _synthesize_recovered_outcome(
    config,
    owner_kind: str,
    owner_row: dict,
    attempt: dict,
    result: dict | None,
    *,
    protocol_error: str | None = None,
    heartbeat=None,
) -> tuple[str, dict | None, str | None]:
    """当进程退出后无 result.json（如被强杀或断电）时，基于引擎持久化记录安全推导恢复结论。"""
    if (
        protocol_error in ("invalid_result", "invalid_host_message", "engine_protocol_overflow")
        and attempt.get("permission_at") is not None
    ):
        return "uncertain", None, protocol_error

    if result is not None and protocol_error is None:
        return result["outcome"], result, (result.get("error") or {}).get("code")

    if attempt.get("permission_at") is None:
        return (
            ("cancelled" if owner_row["cancel_requested_at"] is not None else "retryable"),
            None,
            protocol_error,
        )

    operation_id = attempt["execution"].get("operation_id")
    expected_uid = attempt["execution"].get("expected_uid")
    expected_remote_path = attempt["execution"].get("remote_path")
    if operation_id:
        reason = config.engine_reason("baidu")
        if (
            reason == "engine_incompatible"
            or config.baidu is None
            or config.baidu.build_id != attempt["execution"].get("engine_build_id")
        ):
            return "uncertain", None, "engine_incompatible"
        if reason == "engine_unavailable":
            return "inspect_pending", None, None
        try:
            inspected = (
                inspect_operation(config, operation_id, heartbeat=heartbeat)
                if heartbeat is not None
                else inspect_operation(config, operation_id)
            )
        except EngineImageBusy:
            return "inspect_pending", None, None
        except BaiduInspectTimeout:
            timeout_count = attempt["execution"].get("inspect_timeout_count", 0)
            if type(timeout_count) is not int or timeout_count < 0:
                timeout_count = 0
            if timeout_count < 2:
                logger.warning(
                    "百度操作查回超时，保留恢复现场等待自动重查: owner_kind=%s operation_id=%s timeout_count=%s/3",
                    owner_kind,
                    operation_id,
                    timeout_count + 1,
                )
                return "inspect_timeout_retry", None, "baidu_inspect_timeout"
            logger.warning(
                "百度操作查回连续 3 次超时，保守转为 UNCERTAIN: owner_kind=%s operation_id=%s",
                owner_kind,
                operation_id,
            )
            return "uncertain", None, "baidu_inspect_timeout"
    else:
        inspected = None
    if inspected and inspected.get("found"):
        op = inspected.get("operation") or {}
        cp = inspected.get("upload_checkpoint") or {}
        # 1. 引擎 supervised_ops 已落盘可信成功回执 -> 恢复为 succeeded，绝不重复上传/建目录！
        saved_receipt = op.get("receipt")
        if op.get("state") == "succeeded" and isinstance(saved_receipt, dict):
            return "recovered_succeeded", saved_receipt, None

        # 2. 崩溃窗口保护：引擎刚写入 upload_checkpoint.receipt 尚未同步到 supervised_ops 时同样可信恢复
        cp_rc = cp.get("receipt") if isinstance(cp, dict) else None
        if (
            owner_kind == "task"
            and isinstance(cp_rc, dict)
            and cp.get("operation_id") == operation_id
            and str(cp.get("owner_uid")) == expected_uid
            and cp.get("remote_path") == expected_remote_path
            and cp_rc.get("path") == expected_remote_path
            and type(cp_rc.get("fs_id")) is int
            and cp_rc["fs_id"] > 0
            and cp_rc.get("source") in ("create", "precreate_rapid")
        ):
            recovered = {
                "platform": "baidu",
                "owner_kind": "task",
                "operation_id": operation_id,
                "verified_uid": expected_uid,
                "remote_path": cp_rc["path"],
                "remote_fs_id": str(cp_rc["fs_id"]),
                "size": cp_rc.get("size", 0),
                "md5": cp_rc.get("md5"),
                "source": cp_rc["source"],
                "verified_at": cp_rc.get("verified_at"),
                "resumed_chunks": len(cp.get("completed_chunks") or []),
                "uploaded_chunks": 0,
            }
            return "recovered_succeeded", recovered, None

        # 3. 若已进入成品意图（precreate / create / mkdir）或 uncertain -> 保守标记 UNCERTAIN！
        if (
            op.get("state") in ("finalize_intent", "uncertain")
            or cp.get("finalize_intent")
            or _has_uncleared_finalize_intent(attempt)
        ):
            return "uncertain", None, "finalize_intent_unresolved"

        # 4. 仅处于纯分片上传或尚未发出成品请求 -> 安全允许重试续传（或取消）！
        if owner_kind == "task" and op.get("state") in ("accepted", "running", "cancelled"):
            if owner_row["cancel_requested_at"] is not None:
                return "cancelled", None, None
            return "retryable", None, "interrupted_during_chunks"

        if owner_kind == "directory_operation" and op.get("state") in ("accepted", "cancelled"):
            if owner_row["cancel_requested_at"] is not None:
                return "cancelled", None, None
            return "retryable", None, None

    # 无法查回引擎持久操作或已观测到成品阶段 -> 绝不盲目重试，保守转 UNCERTAIN
    return "uncertain", None, protocol_error or "baidu_result_missing"


def execute_task(supervisor, original: dict) -> None:
    store, config, fault = supervisor.store, supervisor.config, supervisor.fault
    host = None
    try:
        attempt, task = supervisor.current(original)
        if task["cancel_requested_at"] is not None:
            store.finish(original, "cancelled", proof="no_execution_intent")
            return
        deployment = config.baidu
        try:
            if (
                deployment is None
                or task["snapshot"]["target"].get("engine_build_id") != deployment.build_id
            ):
                raise Problem("engine_incompatible", "选定的百度网盘引擎不可用")
            caps = deployment.capabilities()
            if caps.get("supervised_exec") is not True:
                raise Problem("platform_execution_not_implemented", "百度引擎不支持受监督执行")
            asset_ref = task["snapshot"]["assets"][0]
            info = asset_info(
                task["snapshot"]["directory"],
                asset_ref["relative_path"],
                fixed_root="config_version" in task["snapshot"],
                reject_reparse=True,
            )
            local_abs = str((Path(task["snapshot"]["directory"]) / info["relative_path"]).resolve())
            with store.database.read() as conn:
                account = db.get(conn, db.accounts, task["account_id"])
                engine_op = db.one(
                    conn,
                    select(db.engine_operations).where(
                        db.engine_operations.c.task_id == task["id"],
                        db.engine_operations.c.submission_round == task["submission_round"],
                    ),
                )
            if engine_op is None:
                raise Problem("engine_operation_missing", "缺少持久化的百度引擎操作映射")
            if not account.get("credential_reference") or not account.get("remote_user_id"):
                raise Problem("invalid_account", "百度账号缺少有效凭据或 UID")
            directory = config.data_dir / "executions" / original["id"]
            execution = {
                "boot_id": boot_id(),
                "job_name": "Local\\UploadPlatform-" + original["execution_id"],
                "result_path": str(directory / "result.json"),
                "stderr_path": str(directory / "stderr.log"),
                "adapter": "baidu",
                "owner_kind": "task",
                "protocol_version": 1,
                "engine_build_id": deployment.build_id,
                "engine_executable": str(deployment.executable),
                "operation_id": engine_op["id"],
                "input_digest": engine_op["input_digest"],
                "expected_uid": task["snapshot"]["target"]["expected_uid"],
                "credential_reference": account["credential_reference"],
                "remote_path": task["snapshot"]["remote_path"],
                "local_path": local_abs,
            }
        except Problem as exc:
            store.finish(original, "permanent", proof="no_execution_intent", error=exc.code)
            return

        directory.mkdir(parents=True, exist_ok=False)
        if not store.starting(original, execution):
            store.finish(original, "cancelled", proof="no_execution_intent")
            return
        fault("after_intent")
        identity_attempt = {**attempt, "execution": execution}
        ident = identity("task", identity_attempt, execution["operation_id"])
        command = [*deployment.command, "supervised-exec", "--identity-json", json.dumps(ident)]
        host = supervisor.launch_engine(original, execution, command)
        if host is None:
            return

        _supervise_baidu_loop(
            supervisor=supervisor,
            host=host,
            original=original,
            identity_attempt=identity_attempt,
            owner_kind="task",
            ident=ident,
            execution=execution,
            deployment=deployment,
            accept_payload={
                "type": "accept",
                "identity": ident,
                "state_root": str(deployment.state_root),
                "result_path": execution["result_path"],
                "credential_reference": execution["credential_reference"],
                "input_digest": execution["input_digest"],
                "remote_path": execution["remote_path"],
                "local_path": execution["local_path"],
                "conflict_policy": "fail",
            },
        )
    except Exception as exc:
        log_deferred_exception(
            logger,
            "Baidu task supervision deferred",
            exc,
            context=f"attempt={original['id']}",
        )
    finally:
        if host:
            host.close()


def execute_directory(supervisor, original: dict) -> None:
    store, config, fault = supervisor.store, supervisor.config, supervisor.fault
    host = None
    try:
        attempt, op = supervisor.current_directory(original)
        if op["cancel_requested_at"] is not None:
            store.finish_directory(original, "cancelled", proof="no_execution_intent")
            return
        deployment = config.baidu
        try:
            if (
                deployment is None
                or op["snapshot"]["target"].get("engine_build_id") != deployment.build_id
            ):
                raise Problem("engine_incompatible", "选定的百度网盘引擎不可用")
            caps = deployment.capabilities()
            if caps.get("supervised_exec") is not True:
                raise Problem("platform_execution_not_implemented", "百度引擎不支持受监督执行")
            with store.database.read() as conn:
                account = db.get(conn, db.accounts, op["account_id"])
                engine_op = db.one(
                    conn,
                    select(db.engine_operations).where(
                        db.engine_operations.c.directory_operation_id == op["id"],
                        db.engine_operations.c.submission_round == op["submission_round"],
                    ),
                )
            if engine_op is None:
                raise Problem("engine_operation_missing", "缺少持久化的百度目录操作映射")
            if not account.get("credential_reference") or not account.get("remote_user_id"):
                raise Problem("invalid_account", "百度账号缺少有效凭据或 UID")
            directory = config.data_dir / "executions" / original["id"]
            execution = {
                "boot_id": boot_id(),
                "job_name": "Local\\UploadPlatform-Dir-" + original["execution_id"],
                "result_path": str(directory / "result.json"),
                "stderr_path": str(directory / "stderr.log"),
                "adapter": "baidu",
                "owner_kind": "directory_operation",
                "protocol_version": 1,
                "engine_build_id": deployment.build_id,
                "engine_executable": str(deployment.executable),
                "operation_id": engine_op["id"],
                "input_digest": engine_op["input_digest"],
                "expected_uid": op["snapshot"]["target"]["expected_uid"],
                "credential_reference": account["credential_reference"],
                "remote_path": op["remote_path"],
            }
        except Problem as exc:
            store.finish_directory(
                original, "permanent", proof="no_execution_intent", error=exc.code
            )
            return

        directory.mkdir(parents=True, exist_ok=False)
        if not store.starting_directory(original, execution):
            store.finish_directory(original, "cancelled", proof="no_execution_intent")
            return
        fault("after_intent")
        identity_attempt = {**attempt, "execution": execution}
        ident = identity("directory_operation", identity_attempt, execution["operation_id"])
        command = [*deployment.command, "supervised-exec", "--identity-json", json.dumps(ident)]
        host = supervisor.launch_engine(original, execution, command)
        if host is None:
            return

        _supervise_baidu_loop(
            supervisor=supervisor,
            host=host,
            original=original,
            identity_attempt=identity_attempt,
            owner_kind="directory_operation",
            ident=ident,
            execution=execution,
            deployment=deployment,
            accept_payload={
                "type": "accept",
                "identity": ident,
                "state_root": str(deployment.state_root),
                "result_path": execution["result_path"],
                "credential_reference": execution["credential_reference"],
                "input_digest": execution["input_digest"],
                "remote_path": execution["remote_path"],
                "conflict_policy": "fail",
            },
        )
    except Exception as exc:
        log_deferred_exception(
            logger,
            "Baidu directory supervision deferred",
            exc,
            context=f"attempt={original['id']}",
        )
    finally:
        if host:
            host.close()


def _supervise_baidu_loop(
    *,
    supervisor,
    host: JobHost,
    original: dict,
    identity_attempt: dict,
    owner_kind: str,
    ident: dict,
    execution: dict,
    deployment,
    accept_payload: dict,
) -> None:
    store, config, fault = supervisor.store, supervisor.config, supervisor.fault
    is_dir = owner_kind == "directory_operation"
    operation_id = execution["operation_id"]

    start = heartbeat = time.monotonic()
    cancel_interval = min(0.5, config.poll_seconds * 2)
    last_cancel_check = start - cancel_interval
    accept_sent = False
    permitted = False
    cancel_sent = False
    in_finalize = False
    output_closed = False
    error = None

    while True:
        now_mono = time.monotonic()
        if now_mono - heartbeat >= config.heartbeat_seconds:
            if is_dir:
                store.heartbeat_directory(original)
            else:
                store.heartbeat(original)
            heartbeat = time.monotonic()

        can_cancel = not cancel_sent and not in_finalize and not (is_dir and permitted)
        if can_cancel and now_mono - last_cancel_check >= cancel_interval:
            last_cancel_check = now_mono
            cancelled_at = (
                supervisor.directory_cancel_requested_at(original["operation_id"])
                if is_dir
                else supervisor.cancel_requested_at(original["task_id"])
            )
            if cancelled_at is not None:
                if not accept_sent:
                    # 尚未进入 accept 协议握手，直接关闭 stdin 并进入统一退出收尾，避免误发 cancel 破坏握手
                    if host.stdin:
                        try:
                            host.stdin.close()
                        except OSError:
                            pass
                    cancel_sent = True
                    break
                elif not permitted or not is_dir:
                    try:
                        host.send({"type": "cancel", "identity": ident})
                    except OSError:
                        pass
                    cancel_sent = True

        if not permitted and now_mono - start > config.handshake_timeout:
            error = "engine_handshake_timeout"
            break
        if getattr(host, "protocol_overflow", False):
            error = "engine_protocol_overflow"
            break
        if output_closed:
            if host.exited():
                break
            time.sleep(min(config.poll_seconds, 0.1))
            continue

        try:
            line = host.messages.get(timeout=min(config.poll_seconds, 0.1))
        except queue.Empty:
            if host.exited() and host.messages.empty():
                break
            continue
        if line is None:
            output_closed = True
            continue

        try:
            message = BaiduMessage.model_validate_json(line)
            verify_identity(message, owner_kind, identity_attempt, operation_id)

            if message.type == "hello":
                if accept_sent:
                    raise Problem("invalid_handshake", "收到重复百度引擎握手", 409)
                accept_sent = True
                host.send(accept_payload)
            elif message.type == "progress":
                if message.phase == "accepted":
                    if is_dir:
                        store.baidu_accepted_directory(original, message)
                        allowed = store.baidu_permit_directory(original)
                    else:
                        store.baidu_accepted(original, message)
                        allowed = store.baidu_permit(original)
                    if not allowed:
                        try:
                            host.send({"type": "cancel", "identity": ident})
                        except OSError:
                            pass
                        cancel_sent = True
                        continue
                    permitted = True
                    fault("after_permission")
                    host.send({"type": "permit", "identity": ident})
                else:
                    if message.phase in FINALIZE_PHASES:
                        in_finalize = True
                    elif message.phase == "uploading_chunks":
                        in_finalize = False
                    if is_dir:
                        store.baidu_event_directory(original, message)
                    else:
                        store.baidu_event(original, message)
            elif message.result_path != execution["result_path"]:
                raise Problem("invalid_result_path", "百度结果路径不属于本次执行", 409)
        except (OSError, ValidationError, Problem) as exc:
            if isinstance(exc, Problem) and exc.code == "execution_fenced":
                raise
            error = "invalid_host_message"
            break

    deadline = time.monotonic() + config.cancel_timeout
    while not host.exited() and time.monotonic() < deadline:
        if time.monotonic() - heartbeat >= config.heartbeat_seconds:
            if is_dir:
                store.heartbeat_directory(original)
            else:
                store.heartbeat(original)
            heartbeat = time.monotonic()
        time.sleep(0.02)
    fault("before_tree_verification")
    if host.active_count() or not host.exited():
        if not host.stop(config.cancel_timeout):
            return
    if is_dir:
        store.confirm_exit_directory(original, "job_empty_and_host_exited")
        attempt, owner_row = supervisor.current_directory(original)
    else:
        store.confirm_exit(original, "job_empty_and_host_exited")
        attempt, owner_row = supervisor.current(original)

    result = None
    if error not in ("invalid_host_message", "engine_protocol_overflow"):
        try:
            result = read_baidu_result(attempt, owner_kind)
        except Problem:
            result, error = None, "invalid_result"
    fault("after_result_before_commit")

    _finish_exited(
        store,
        original,
        owner_kind,
        owner_row,
        attempt,
        result,
        error,
        proof="job_empty_and_host_exited",
        recovery=False,
    )


def recover_owner(supervisor, original: dict, owner_kind: str, proof: str) -> None:
    is_dir = owner_kind == "directory_operation"
    attempt, owner_row = (
        supervisor.current_directory(original) if is_dir else supervisor.current(original)
    )
    result, error = None, None
    try:
        result = read_baidu_result(attempt, owner_kind)
    except Problem:
        error = "invalid_result"
    _finish_exited(
        supervisor.store,
        original,
        owner_kind,
        owner_row,
        attempt,
        result,
        error,
        proof=proof,
        recovery=True,
    )


def _finish_exited(
    store, original, owner_kind, owner_row, attempt, result, error, *, proof, recovery
):
    is_dir = owner_kind == "directory_operation"
    heartbeat = (
        None
        if recovery
        else (
            (lambda: store.heartbeat_directory(original))
            if is_dir
            else (lambda: store.heartbeat(original))
        )
    )
    outcome, payload_obj, derived_err = _synthesize_recovered_outcome(
        store.config,
        owner_kind,
        owner_row,
        attempt,
        result,
        protocol_error=error,
        heartbeat=heartbeat,
    )
    finish = store.finish_directory if is_dir else store.finish
    if outcome == "inspect_pending":
        store.await_baidu_inspection(original, directory=is_dir, recovery=recovery)
    elif outcome == "inspect_timeout_retry":
        store.await_baidu_inspection(
            original,
            directory=is_dir,
            recovery=recovery,
            reason="baidu_inspect_timeout",
        )
    elif outcome == "recovered_succeeded":
        finish(original, "succeeded", proof=proof, recovered_receipt=payload_obj, recovery=recovery)
    else:
        finish(
            original,
            outcome,
            proof=proof,
            result=payload_obj,
            error=error or derived_err,
            recovery=recovery,
        )
