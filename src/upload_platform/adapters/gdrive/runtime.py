"""Google Drive 受监督进程桥接：父目录 ID 直传、两阶段受理/许可执行、成品窗口 probe-operation 保守恢复及目录浏览/按 ID 查询。"""

import json
import logging
from pathlib import Path
import shutil
import time

from pydantic import ValidationError
from sqlalchemy import select

from upload_platform.adapters._cloud_supervised import (
    inspect_engine_operation,
    log_short_host_failure,
    read_bounded_json,
    run_short_supervised_query,
    supervise_two_phase_loop,
)
from upload_platform.adapters.gdrive.protocol import (
    GDRIVE_REMOTE_FS_ID_PATTERN,
    GDriveMessage,
    identity,
    validate_gdrive_receipt,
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
FINALIZE_PHASES = frozenset({"create_intent", "mkdir_intent"})


class GDriveInspectTimeout(Exception):
    """Google Drive 引擎只读查回子进程超过本地超时阈值。"""


def _has_uncleared_finalize_intent(attempt: dict) -> bool:
    observed = attempt.get("execution", {}).get("observed_events", {})
    if not isinstance(observed, dict):
        return False
    return any(isinstance(v, dict) and v.get("phase") in FINALIZE_PHASES for v in observed.values())


def read_gdrive_result(attempt: dict, owner_kind: str) -> dict | None:
    path = attempt["execution"].get("result_path")
    if not path or not Path(path).exists():
        return None
    operation_id = attempt["execution"].get("operation_id")
    if not operation_id:
        raise Problem("invalid_result", "Google Drive 执行记录缺少 operation_id", 409)
    raw = read_bounded_json(Path(path), engine_label="Google Drive ", error_code="invalid_result")
    try:
        return verify_result(raw, owner_kind, attempt, operation_id).model_dump()
    except (ValueError, ValidationError) as exc:
        raise Problem("invalid_result", "Google Drive 引擎结果文件结构无效", 409) from exc


def inspect_operation(config, operation_id: str, *, heartbeat=None) -> dict | None:
    """只读查回 Google Drive 引擎持久化操作与脱敏断点记录（零网络请求）。"""
    return inspect_engine_operation(
        config,
        deployment=getattr(config, "gdrive", None),
        operation_id=operation_id,
        engine_label="Google Drive ",
        job_tag="GDrive",
        timeout_attr="gdrive_inspect_timeout",
        timeout_exc_cls=GDriveInspectTimeout,
        target_logger=logger,
        heartbeat=heartbeat,
    )


def probe_operation(
    config,
    operation_id: str,
    *,
    expected_uid: str,
    credential_reference: str,
    heartbeat=None,
) -> dict | None:
    """成品窗口崩溃后的受监督只读远端核验（200/201 -> succeeded, 308 -> retryable, 404/不符 -> uncertain）。"""
    deployment = getattr(config, "gdrive", None)
    if deployment is None or not expected_uid or not credential_reference:
        return None
    query_id = uid()
    directory = config.data_dir / "queries" / ("probe-" + query_id)
    host = None
    try:
        directory.mkdir(parents=True, exist_ok=False)
        result_path = directory / "result.json"
        execution = {
            "boot_id": boot_id(),
            "job_name": "Local\\UploadPlatform-GDriveProbe-" + query_id,
            "result_path": str(result_path),
            "stderr_path": str(directory / "stderr.log"),
            "engine_build_id": deployment.build_id,
        }
        host = JobHost(
            execution,
            lambda _: None,
            command=[*deployment.command, "probe-operation"],
            kill_on_close=True,
            isolation=config.isolation,
        )
        host.send(
            {
                "protocol_version": 1,
                "operation_id": operation_id,
                "state_root": str(deployment.state_root),
                "result_path": str(result_path),
                "oauth_client_file": str(deployment.oauth_client_file),
                "proxy_url": deployment.proxy_url,
                "expected_uid": expected_uid,
                "credential_reference": credential_reference,
            }
        )
        timeout = getattr(config, "gdrive_query_timeout", 60)
        hb_interval = getattr(config, "heartbeat_seconds", 10)
        last_hb = time.monotonic()
        deadline = last_hb + timeout
        while (not host.exited() or host.active_count()) and time.monotonic() < deadline:
            if heartbeat is not None and time.monotonic() - last_hb >= hb_interval:
                heartbeat()
                last_hb = time.monotonic()
            time.sleep(0.05)
        if not host.exited() or host.active_count():
            host.stop(3)
            log_short_host_failure(
                logger,
                "Google Drive 成品状态探针",
                host,
                detail=f"超时({timeout}s)",
                extra=f"operation_id={operation_id}",
            )
            return None
        if not result_path.is_file():
            return None
        data = read_bounded_json(
            result_path, engine_label="Google Drive ", error_code="invalid_result"
        )
        if (
            data.get("protocol_version") != 1
            or data.get("engine_build_id") != deployment.build_id
            or data.get("operation_id") != operation_id
        ):
            return None
        return data
    except EngineImageBusy:
        raise
    except (OSError, ValueError, BadExecutableFormat, Problem) as exc:
        if isinstance(exc, Problem) and exc.code == "execution_fenced":
            raise
        log_short_host_failure(
            logger,
            "Google Drive 成品状态探针",
            host,
            detail=format_exception_summary(exc, max_chars=240),
            extra=f"operation_id={operation_id}",
        )
        return None
    finally:
        if host is not None:
            host.close()
        shutil.rmtree(directory, ignore_errors=True)


def _gdrive_short_query(
    config,
    account: dict,
    subcommand: str,
    request_fields: dict,
    *,
    database=None,
) -> dict:
    deployment = getattr(config, "gdrive", None)
    extra_fields = {}
    if deployment is not None:
        oauth_status = deployment.oauth_client_status()
        if oauth_status is not None:
            raise Problem(
                oauth_status,
                "Google Drive OAuth 客户端配置缺失或无效，请核对私有配置文件",
                409,
            )
        extra_fields = {
            "oauth_client_file": str(deployment.oauth_client_file),
            "proxy_url": deployment.proxy_url,
        }
    return run_short_supervised_query(
        config,
        platform="gdrive",
        platform_label="Google Drive ",
        job_tag="GDrive",
        deployment=deployment,
        account=account,
        subcommand=subcommand,
        request_fields={**extra_fields, **request_fields},
        timeout_attr="gdrive_query_timeout",
        credential_invalid_msg="Google Drive 授权已失效，请在账号页重新完成浏览器授权",
        target_logger=logger,
        database=database,
    )


def list_remote_dir(
    config,
    account: dict,
    remote_dir: str = "/",
    *,
    parent_id: str | None = None,
    page_size: int = 100,
    page_token: str | None = None,
    database=None,
) -> dict:
    from upload_platform.application.contracts import (
        GDRIVE_FOLDER_ID_PATTERN,
        normalize_cloud_remote_path,
    )

    try:
        normalized = normalize_cloud_remote_path(remote_dir)
    except ValueError as exc:
        raise Problem("invalid_path", str(exc)) from exc
    clean_parent = None
    if parent_id is not None:
        stripped = parent_id.strip()
        if stripped and stripped != "/":
            if not GDRIVE_FOLDER_ID_PATTERN.fullmatch(stripped):
                raise Problem("invalid_path", "父目录 ID 格式非法")
            clean_parent = stripped
    if clean_parent in (None, "root") and normalized != "/":
        raise Problem(
            "invalid_path",
            "Google Drive 浏览非根目录必须提供对应的父目录 ID（parent_id）",
            422,
        )
    clamped_page_size = max(1, min(page_size, 200))
    data = _gdrive_short_query(
        config,
        account,
        "supervised-list-dir",
        {
            "dir": normalized,
            "parent_id": clean_parent,
            "page_size": clamped_page_size,
            "page_token": page_token.strip()
            if isinstance(page_token, str) and page_token.strip()
            else None,
        },
        database=database,
    )
    if data.get("outcome") != "succeeded":
        code = (data.get("error") or {}).get("code") or "QUERY_FAILED"
        # 仅明确的 CREDENTIAL_INVALID（invalid_grant）才将账号标为失效；OAUTH_CLIENT_INVALID 或代理网络错误绝不废号！
        if code == "CREDENTIAL_INVALID" and data.get("outcome") == "failed":
            if database is not None:
                from upload_platform.application.accounts import schedule_renewal

                with database.transaction() as conn:
                    schedule_renewal(conn, account["id"], account, now())
            raise Problem(
                "credential_invalid", "Google Drive 授权已失效，请在账号页重新完成浏览器授权", 409
            )
        if code in ("REMOTE_BASE_DIR_NOT_FOUND", "DIR_NOT_FOUND"):
            raise Problem("not_found", f"远端目录不存在或无访问权限: {normalized}", 404)
        if code in ("OAUTH_CLIENT_NOT_CONFIGURED", "OAUTH_CLIENT_INVALID"):
            raise Problem(code.lower(), "Google Drive OAuth 客户端配置缺失或无效", 409)
        raise Problem("remote_query_failed", f"浏览 Google Drive 目录失败: {code}", 503)

    items = []
    for raw in data.get("items") or []:
        if not isinstance(raw, dict):
            continue
        fs_id = raw.get("fs_id")
        if not isinstance(fs_id, str) or not fs_id:
            continue
        items.append(
            {
                "fs_id": fs_id,
                "path": raw.get("path") or normalized,
                "server_filename": raw.get("name") or "",
                "size": 0,
                "isdir": 1,
                "writable": bool(raw.get("writable", False)),
            }
        )
    return {
        "dir": data.get("dir", normalized),
        "parent_id": data.get("parent_id", clean_parent or "root"),
        "items": items,
        "next_page_token": data.get("next_page_token"),
    }


def stat_remote_file(config, account: dict, file_id: str, *, database=None) -> dict:
    from upload_platform.application.contracts import GDRIVE_FOLDER_ID_PATTERN

    cleaned = file_id.strip() if isinstance(file_id, str) else ""
    if not cleaned or (cleaned != "root" and not GDRIVE_FOLDER_ID_PATTERN.fullmatch(cleaned)):
        raise Problem("invalid_path", "Google Drive 对象 ID 格式非法")
    data = _gdrive_short_query(
        config,
        account,
        "supervised-stat",
        {"file_id": cleaned},
        database=database,
    )
    if data.get("outcome") != "succeeded":
        code = (data.get("error") or {}).get("code") or "QUERY_FAILED"
        if code == "CREDENTIAL_INVALID" and data.get("outcome") == "failed":
            if database is not None:
                from upload_platform.application.accounts import schedule_renewal

                with database.transaction() as conn:
                    schedule_renewal(conn, account["id"], account, now())
            raise Problem(
                "credential_invalid", "Google Drive 授权已失效，请在账号页重新完成浏览器授权", 409
            )
        if code in ("OAUTH_CLIENT_NOT_CONFIGURED", "OAUTH_CLIENT_INVALID"):
            raise Problem(code.lower(), "Google Drive OAuth 客户端配置缺失或无效", 409)
        raise Problem("remote_query_failed", f"查询 Google Drive 对象失败: {code}", 503)
    return {
        "file_id": data.get("file_id", cleaned),
        "exists": bool(data.get("exists")),
        "trashed": bool(data.get("trashed")),
        "item": data.get("item"),
    }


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
    """当进程异常退出缺少 result.json 时，按本地只读查回与 probe-operation 严格推导保守恢复结论。"""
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
    credential_ref = attempt["execution"].get("credential_reference")
    if operation_id:
        reason = config.engine_reason("gdrive")
        if (
            reason == "engine_incompatible"
            or config.gdrive is None
            or config.gdrive.build_id != attempt["execution"].get("engine_build_id")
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
        except GDriveInspectTimeout:
            timeout_count = attempt["execution"].get("inspect_timeout_count", 0)
            if type(timeout_count) is not int or timeout_count < 0:
                timeout_count = 0
            if timeout_count < 2:
                logger.warning(
                    "Google Drive 操作查回超时，保留恢复现场等待自动重查: owner_kind=%s operation_id=%s timeout_count=%s/3",
                    owner_kind,
                    operation_id,
                    timeout_count + 1,
                )
                return "inspect_timeout_retry", None, "gdrive_inspect_timeout"
            logger.warning(
                "Google Drive 操作查回连续 3 次超时，保守转为 UNCERTAIN: owner_kind=%s operation_id=%s",
                owner_kind,
                operation_id,
            )
            return "uncertain", None, "gdrive_inspect_timeout"
    else:
        inspected = None

    if inspected and inspected.get("found"):
        op = inspected.get("operation") or {}
        cp = inspected.get("upload_checkpoint") or {}

        # 1. 本地操作记录或断点已落盘有效成功回执 -> 直接恢复为 succeeded
        for candidate_rc in (
            op.get("receipt"),
            cp.get("receipt") if isinstance(cp, dict) else None,
        ):
            if isinstance(candidate_rc, dict):
                try:
                    validate_gdrive_receipt(
                        candidate_rc,
                        owner_kind=owner_kind,
                        operation_id=operation_id,
                        expected_uid=expected_uid,
                        remote_path=expected_remote_path,
                    )
                    return "recovered_succeeded", candidate_rc, None
                except ValueError:
                    return "uncertain", None, "invalid_recovered_receipt"

        segments = op.get("segments") if isinstance(op.get("segments"), list) else []
        had_finalize = (
            op.get("state") in ("finalize_intent", "uncertain")
            or any(
                isinstance(seg, dict)
                and seg.get("mkdir_intent")
                and not seg.get("resolved_folder_id")
                for seg in segments
            )
            or (isinstance(cp, dict) and bool(cp.get("finalize_intent")))
            or _has_uncleared_finalize_intent(attempt)
        )

        # 2. 已进入成品意图阶段（create_intent / mkdir_intent）：调用受监督只读 probe-operation 严格核验
        if had_finalize:
            try:
                probed = (
                    probe_operation(
                        config,
                        operation_id,
                        expected_uid=expected_uid or "",
                        credential_reference=credential_ref or "",
                        heartbeat=heartbeat,
                    )
                    if expected_uid and credential_ref
                    else None
                )
            except EngineImageBusy:
                return "inspect_pending", None, None

            if isinstance(probed, dict):
                p_outcome = probed.get("outcome")
                p_rc = probed.get("receipt")
                if p_outcome == "succeeded" and isinstance(p_rc, dict):
                    try:
                        validate_gdrive_receipt(
                            p_rc,
                            owner_kind=owner_kind,
                            operation_id=operation_id,
                            expected_uid=expected_uid,
                            remote_path=expected_remote_path,
                        )
                        return "recovered_succeeded", p_rc, None
                    except ValueError:
                        return "uncertain", None, "invalid_probed_receipt"
                # 仅当 Session URI 0 字节探针正面返回 308 未完成证明且未请求取消时，安全转重试补传尾块
                if (
                    owner_kind == "task"
                    and p_outcome == "retryable"
                    and probed.get("verified_uid") == expected_uid
                    and owner_row["cancel_requested_at"] is None
                ):
                    return "probed_308_retryable", None, "resumable_session_308_incomplete"
                p_err = (probed.get("error") or {}).get("code")
                return "uncertain", None, p_err or "finalize_intent_unresolved"
            return "uncertain", None, "finalize_intent_unresolved"

        # 3. 尚未进入成品阶段（仅处于分块期或初始化期）-> 安全取消或断点续传
        if owner_kind == "task" and op.get("state") in (
            "accepted",
            "running",
            "cancelled",
            "failed",
        ):
            if owner_row["cancel_requested_at"] is not None:
                return "cancelled", None, None
            return "retryable", None, "interrupted_during_chunks"

        if owner_kind == "directory_operation" and op.get("state") in (
            "accepted",
            "running",
            "cancelled",
            "failed",
        ):
            if owner_row["cancel_requested_at"] is not None:
                return "cancelled", None, None
            return "retryable", None, None

    return "uncertain", None, protocol_error or "gdrive_result_missing"


def execute_task(supervisor, original: dict) -> None:
    store, config, fault = supervisor.store, supervisor.config, supervisor.fault
    host = None
    try:
        attempt, task = supervisor.current(original)
        if task["cancel_requested_at"] is not None:
            store.finish(original, "cancelled", proof="no_execution_intent")
            return
        deployment = config.gdrive
        try:
            if (
                deployment is None
                or task["snapshot"]["target"].get("engine_build_id") != deployment.build_id
            ):
                raise Problem("engine_incompatible", "选定的 Google Drive 引擎不可用")
            caps = deployment.capabilities()
            if caps.get("supervised_exec") is not True:
                raise Problem(
                    "platform_execution_not_implemented", "Google Drive 引擎不支持受监督执行"
                )
            oauth_status = deployment.oauth_client_status()
            if oauth_status is not None:
                raise Problem(
                    oauth_status.upper(),
                    "Google Drive OAuth 客户端配置缺失或无效，无法执行上传",
                )
            asset_ref = task["snapshot"]["assets"][0]
            info = asset_info(
                task["snapshot"]["directory"],
                asset_ref["relative_path"],
                fixed_root="config_version" in task["snapshot"],
                reject_reparse=True,
            )
            local_abs = str((Path(task["snapshot"]["directory"]) / info["relative_path"]).resolve())
            parent_dir_op_id = task.get("parent_directory_operation_id")
            with store.database.read() as conn:
                account = db.get(conn, db.accounts, task["account_id"])
                engine_op = db.one(
                    conn,
                    select(db.engine_operations).where(
                        db.engine_operations.c.task_id == task["id"],
                        db.engine_operations.c.submission_round == task["submission_round"],
                    ),
                )
                parent_op = (
                    db.get(conn, db.directory_operations, parent_dir_op_id)
                    if parent_dir_op_id is not None
                    else None
                )
            if engine_op is None:
                raise Problem("engine_operation_missing", "缺少持久化的 Google Drive 引擎操作映射")
            if not account.get("credential_reference") or not account.get("remote_user_id"):
                raise Problem("invalid_account", "Google Drive 账号缺少有效凭据或账号标识")
            if parent_dir_op_id is None:
                # 仅目标本身位于根目录 "/" 的顶层文件允许无父目录操作并直传 "root"
                remote_path = task["snapshot"]["remote_path"]
                if remote_path.count("/") != 1:
                    raise Problem(
                        "PARENT_FOLDER_ID_MISSING",
                        "非根目录文件缺少父目录操作绑定，禁止回退至根目录",
                    )
                parent_folder_id = "root"
            else:
                raw_fid = (parent_op.get("remote_fs_id") or "").strip() if parent_op else ""
                if (
                    not raw_fid
                    or raw_fid == "root"
                    or not GDRIVE_REMOTE_FS_ID_PATTERN.fullmatch(raw_fid)
                ):
                    raise Problem(
                        "PARENT_FOLDER_ID_MISSING",
                        "父目录操作缺少有效的远端 folder_id，禁止静默回退至根目录",
                    )
                parent_folder_id = raw_fid

            directory = config.data_dir / "executions" / original["id"]
            execution = {
                "boot_id": boot_id(),
                "job_name": "Local\\UploadPlatform-" + original["execution_id"],
                "result_path": str(directory / "result.json"),
                "stderr_path": str(directory / "stderr.log"),
                "adapter": "gdrive",
                "owner_kind": "task",
                "protocol_version": 1,
                "engine_build_id": deployment.build_id,
                "engine_executable": str(deployment.executable),
                "operation_id": engine_op["id"],
                "input_digest": engine_op["input_digest"],
                "expected_uid": task["snapshot"]["target"]["expected_uid"],
                "credential_reference": account["credential_reference"],
                "remote_path": task["snapshot"]["remote_path"],
                "parent_folder_id": parent_folder_id,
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

        supervise_two_phase_loop(
            supervisor=supervisor,
            host=host,
            original=original,
            identity_attempt=identity_attempt,
            owner_kind="task",
            ident=ident,
            execution=execution,
            accept_payload={
                "type": "accept",
                "identity": ident,
                "state_root": str(deployment.state_root),
                "result_path": execution["result_path"],
                "oauth_client_file": str(deployment.oauth_client_file),
                "proxy_url": deployment.proxy_url,
                "credential_reference": execution["credential_reference"],
                "input_digest": execution["input_digest"],
                "remote_path": execution["remote_path"],
                "parent_folder_id": execution["parent_folder_id"],
                "local_path": execution["local_path"],
                "conflict_policy": "fail",
            },
            message_cls=GDriveMessage,
            verify_identity_fn=verify_identity,
            read_result_fn=read_gdrive_result,
            finish_exited_fn=_finish_exited,
            finalize_phases=FINALIZE_PHASES,
            engine_label="Google Drive ",
        )
    except Exception as exc:
        log_deferred_exception(
            logger,
            "GDrive task supervision deferred",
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
        deployment = config.gdrive
        try:
            if (
                deployment is None
                or op["snapshot"]["target"].get("engine_build_id") != deployment.build_id
            ):
                raise Problem("engine_incompatible", "选定的 Google Drive 引擎不可用")
            caps = deployment.capabilities()
            if caps.get("supervised_exec") is not True:
                raise Problem(
                    "platform_execution_not_implemented", "Google Drive 引擎不支持受监督执行"
                )
            oauth_status = deployment.oauth_client_status()
            if oauth_status is not None:
                raise Problem(
                    oauth_status.upper(),
                    "Google Drive OAuth 客户端配置缺失或无效，无法执行目录准备",
                )
            parent_op_id = op.get("parent_operation_id")
            with store.database.read() as conn:
                account = db.get(conn, db.accounts, op["account_id"])
                engine_op = db.one(
                    conn,
                    select(db.engine_operations).where(
                        db.engine_operations.c.directory_operation_id == op["id"],
                        db.engine_operations.c.submission_round == op["submission_round"],
                    ),
                )
                parent_op = (
                    db.get(conn, db.directory_operations, parent_op_id)
                    if parent_op_id is not None
                    else None
                )
            if engine_op is None:
                raise Problem("engine_operation_missing", "缺少持久化的 Google Drive 目录操作映射")
            if not account.get("credential_reference") or not account.get("remote_user_id"):
                raise Problem("invalid_account", "Google Drive 账号缺少有效凭据或账号标识")

            if parent_op_id is None:
                has_parent_operation = False
                parent_folder_id = None
                raw_target_dir_id = op["snapshot"]["target"]["options"].get("remote_directory_id")
                remote_directory_id = (
                    raw_target_dir_id.strip()
                    if isinstance(raw_target_dir_id, str)
                    and raw_target_dir_id.strip()
                    and raw_target_dir_id.strip() != "root"
                    else None
                )
            else:
                has_parent_operation = True
                remote_directory_id = None
                raw_fid = (parent_op.get("remote_fs_id") or "").strip() if parent_op else ""
                if (
                    not raw_fid
                    or raw_fid == "root"
                    or not GDRIVE_REMOTE_FS_ID_PATTERN.fullmatch(raw_fid)
                ):
                    raise Problem(
                        "PARENT_FOLDER_ID_MISSING",
                        "父目录操作缺少有效的远端 folder_id，禁止静默回退至根目录",
                    )
                parent_folder_id = raw_fid

            directory = config.data_dir / "executions" / original["id"]
            execution = {
                "boot_id": boot_id(),
                "job_name": "Local\\UploadPlatform-Dir-" + original["execution_id"],
                "result_path": str(directory / "result.json"),
                "stderr_path": str(directory / "stderr.log"),
                "adapter": "gdrive",
                "owner_kind": "directory_operation",
                "protocol_version": 1,
                "engine_build_id": deployment.build_id,
                "engine_executable": str(deployment.executable),
                "operation_id": engine_op["id"],
                "input_digest": engine_op["input_digest"],
                "expected_uid": op["snapshot"]["target"]["expected_uid"],
                "credential_reference": account["credential_reference"],
                "remote_path": op["remote_path"],
                "has_parent_operation": has_parent_operation,
                "parent_folder_id": parent_folder_id,
                "remote_directory_id": remote_directory_id,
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

        supervise_two_phase_loop(
            supervisor=supervisor,
            host=host,
            original=original,
            identity_attempt=identity_attempt,
            owner_kind="directory_operation",
            ident=ident,
            execution=execution,
            accept_payload={
                "type": "accept",
                "identity": ident,
                "state_root": str(deployment.state_root),
                "result_path": execution["result_path"],
                "oauth_client_file": str(deployment.oauth_client_file),
                "proxy_url": deployment.proxy_url,
                "credential_reference": execution["credential_reference"],
                "input_digest": execution["input_digest"],
                "remote_path": execution["remote_path"],
                "has_parent_operation": execution["has_parent_operation"],
                "parent_folder_id": execution["parent_folder_id"],
                "remote_directory_id": execution["remote_directory_id"],
                "conflict_policy": "fail",
            },
            message_cls=GDriveMessage,
            verify_identity_fn=verify_identity,
            read_result_fn=read_gdrive_result,
            finish_exited_fn=_finish_exited,
            finalize_phases=FINALIZE_PHASES,
            engine_label="Google Drive ",
        )
    except Exception as exc:
        log_deferred_exception(
            logger,
            "GDrive directory supervision deferred",
            exc,
            context=f"attempt={original['id']}",
        )
    finally:
        if host:
            host.close()


def recover_owner(supervisor, original: dict, owner_kind: str, proof: str) -> None:
    is_dir = owner_kind == "directory_operation"
    attempt, owner_row = (
        supervisor.current_directory(original) if is_dir else supervisor.current(original)
    )
    result, error = None, None
    try:
        result = read_gdrive_result(attempt, owner_kind)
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
        store.await_baidu_inspection(
            original, directory=is_dir, recovery=recovery, reason="gdrive_inspect_pending"
        )
    elif outcome == "inspect_timeout_retry":
        store.await_baidu_inspection(
            original,
            directory=is_dir,
            recovery=recovery,
            reason="gdrive_inspect_timeout",
        )
    elif outcome == "recovered_succeeded":
        finish(original, "succeeded", proof=proof, recovered_receipt=payload_obj, recovery=recovery)
    elif outcome == "probed_308_retryable":
        finish(
            original,
            "retryable",
            proof=proof,
            error=error or derived_err,
            recovery=recovery,
            probe_retryable_verified=True,
        )
    else:
        finish(
            original,
            outcome,
            proof=proof,
            result=payload_obj,
            error=error or derived_err,
            recovery=recovery,
        )
