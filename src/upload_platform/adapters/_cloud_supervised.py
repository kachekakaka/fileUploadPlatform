"""网盘受监督引擎（百度网盘 / Google Drive）共用的有界 JSON 读取、只读查回、短查询与两阶段许可监督循环。"""

import logging
from pathlib import Path
import queue
import shutil
import time
import json

from pydantic import ValidationError
from sqlalchemy import select

from upload_platform.domain.core import Problem, uid
from upload_platform.infrastructure import database as db
from upload_platform.infrastructure.diagnostics import format_exception_summary
from upload_platform.infrastructure.windows import (
    BadExecutableFormat,
    EngineImageBusy,
    JobHost,
    boot_id,
)

MAX_RESULT_BYTES = 4 * 1024 * 1024


def log_short_host_failure(
    target_logger: logging.Logger,
    action: str,
    host: JobHost | None,
    *,
    detail: str,
    extra: str = "",
) -> None:
    exit_code = host.exit_code() if host is not None else None
    tail = host.stderr_tail(max_chars=512) if host is not None else ""
    target_logger.warning(
        "%s失败: %s%s exit_code=%s stderr_tail=%s",
        action,
        detail,
        f" {extra}" if extra else "",
        exit_code,
        tail or "<empty>",
    )


def read_bounded_json(
    result_file: Path,
    *,
    engine_label: str,
    error_code: str = "invalid_result",
) -> dict:
    try:
        if str(result_file.resolve()).casefold() != str(result_file.absolute()).casefold():
            raise Problem("invalid_result_path", "结果路径不得重定向", 409)
        with result_file.open("rb") as source:
            content = source.read(MAX_RESULT_BYTES + 1)
        if len(content) > MAX_RESULT_BYTES:
            raise Problem(error_code, f"{engine_label}引擎结果超过大小限制", 409)
        parsed = json.loads(content)
        if not isinstance(parsed, dict):
            raise ValueError("expected json object")
        return parsed
    except Problem:
        raise
    except (OSError, ValueError) as exc:
        raise Problem(error_code, f"{engine_label}引擎结果文件结构无效", 409) from exc


def inspect_engine_operation(
    config,
    *,
    deployment,
    operation_id: str,
    engine_label: str,
    job_tag: str,
    timeout_attr: str,
    timeout_exc_cls: type[Exception],
    target_logger: logging.Logger,
    heartbeat=None,
) -> dict | None:
    """只读查回受监督引擎持久化操作与断点记录（受 JobHost 约束，不修改状态、不发网络请求）。"""
    if deployment is None:
        return None
    query_id = uid()
    directory = config.data_dir / "queries" / ("inspect-" + query_id)
    host = None
    action_label = f"{engine_label}操作状态查回"
    try:
        directory.mkdir(parents=True, exist_ok=False)
        result_path = directory / "result.json"
        execution = {
            "boot_id": boot_id(),
            "job_name": f"Local\\UploadPlatform-{job_tag}Inspect-{query_id}",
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
        timeout = getattr(config, timeout_attr, 45)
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
            log_short_host_failure(
                target_logger,
                action_label,
                host,
                detail=f"超时({timeout}s)",
                extra=f"operation_id={operation_id}",
            )
            raise timeout_exc_cls(f"inspect_operation timed out after {timeout}s")
        if not result_path.is_file():
            log_short_host_failure(
                target_logger,
                action_label,
                host,
                detail="未生成 result.json",
                extra=f"operation_id={operation_id}",
            )
            return None
        data = read_bounded_json(
            result_path, engine_label=engine_label, error_code="invalid_result"
        )
        if (
            data.get("protocol_version") != 1
            or data.get("engine_build_id") != deployment.build_id
            or data.get("operation_id") != operation_id
        ):
            log_short_host_failure(
                target_logger,
                action_label,
                host,
                detail="result.json 身份不匹配",
                extra=f"operation_id={operation_id}",
            )
            return None
        return data
    except (EngineImageBusy, timeout_exc_cls):
        raise
    except (OSError, ValueError, BadExecutableFormat, Problem) as exc:
        if isinstance(exc, Problem) and exc.code == "execution_fenced":
            raise
        log_short_host_failure(
            target_logger,
            action_label,
            host,
            detail=format_exception_summary(exc, max_chars=240),
            extra=f"operation_id={operation_id}",
        )
        return None
    finally:
        if host is not None:
            host.close()
        shutil.rmtree(directory, ignore_errors=True)


def run_short_supervised_query(
    config,
    *,
    platform: str,
    platform_label: str,
    job_tag: str,
    deployment,
    account: dict,
    subcommand: str,
    request_fields: dict,
    timeout_attr: str,
    credential_invalid_msg: str,
    target_logger: logging.Logger,
    database=None,
) -> dict:
    config.require_engine(platform)
    if deployment is None:
        raise Problem("engine_not_configured", f"尚未配置{platform_label}引擎", 409)
    deployment.capabilities()
    if (
        account["platform"] != platform
        or not account.get("remote_user_id")
        or not account.get("credential_reference")
    ):
        raise Problem("invalid_account", f"目标账号不是有效的{platform_label}账号", 409)
    if not account.get("enabled", True):
        raise Problem("account_disabled", f"目标{platform_label}账号已禁用", 409)
    if database is not None:
        with database.read() as conn:
            blocks = db.many(
                conn,
                select(db.account_blocks).where(db.account_blocks.c.account_id == account["id"]),
            )
        if blocks:
            reasons = sorted({b["reason"] for b in blocks})
            if "credential_invalid" in reasons:
                raise Problem("credential_invalid", credential_invalid_msg, 409)
            raise Problem(
                "account_blocked",
                f"该{platform_label}账号当前正在维护或受阻，暂不可执行远端查询",
                409,
            )

    op_id = uid()
    directory = config.data_dir / "queries" / op_id
    host = None
    action_label = f"{platform_label}远端查询"
    try:
        directory.mkdir(parents=True, exist_ok=False)
        result_path = directory / "result.json"
        execution = {
            "boot_id": boot_id(),
            "job_name": f"Local\\UploadPlatform-{job_tag}Query-{op_id}",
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
        timeout = getattr(config, timeout_attr, 60)
        deadline = time.monotonic() + timeout
        while (not host.exited() or host.active_count()) and time.monotonic() < deadline:
            time.sleep(0.05)
        if not host.exited() or host.active_count():
            host.stop(5)
            raise Problem("remote_query_timeout", f"{platform_label}远端查询超时({timeout}s)", 503)
        if not result_path.is_file():
            raise Problem("remote_query_failed", f"{platform_label}远端查询未返回结果", 503)
        data = read_bounded_json(
            result_path, engine_label=platform_label, error_code="remote_query_failed"
        )
        if (
            data.get("protocol_version") != 1
            or data.get("operation_id") != op_id
            or data.get("engine_build_id") != deployment.build_id
        ):
            raise Problem("remote_query_failed", f"{platform_label}远端查询结果身份不符", 503)
        if (
            data.get("outcome") == "succeeded"
            and data.get("verified_uid") != account["remote_user_id"]
        ):
            raise Problem("remote_query_failed", f"{platform_label}远端查询账号标识不符", 503)
        return data
    except Problem as exc:
        log_short_host_failure(
            target_logger,
            action_label,
            host,
            detail=format_exception_summary(exc, max_chars=240),
            extra=f"subcommand={subcommand} operation_id={op_id}",
        )
        raise
    except EngineImageBusy as exc:
        raise Problem("engine_unavailable", "网盘引擎暂不可用，正在等待自动恢复", 409) from exc
    except (OSError, ValueError, BadExecutableFormat) as exc:
        log_short_host_failure(
            target_logger,
            action_label,
            host,
            detail=format_exception_summary(exc, max_chars=240),
            extra=f"subcommand={subcommand} operation_id={op_id}",
        )
        raise Problem("remote_query_failed", f"{platform_label}远端查询进程执行失败", 503) from exc
    finally:
        if host is not None:
            host.close()
        shutil.rmtree(directory, ignore_errors=True)


def supervise_two_phase_loop(
    *,
    supervisor,
    host: JobHost,
    original: dict,
    identity_attempt: dict,
    owner_kind: str,
    ident: dict,
    execution: dict,
    accept_payload: dict,
    message_cls,
    verify_identity_fn,
    read_result_fn,
    finish_exited_fn,
    finalize_phases: set[str] | frozenset[str],
    engine_label: str,
) -> None:
    """两阶段（accept -> accepted -> permit -> progress -> result）通用进程树监督主循环。"""
    store, config, fault = supervisor.store, supervisor.config, supervisor.fault
    is_dir = owner_kind == "directory_operation"
    operation_id = execution["operation_id"]

    start = heartbeat = time.monotonic()
    cancel_interval = min(0.5, config.poll_seconds * 2)
    last_cancel_check = start - cancel_interval
    accept_sent = False
    permitted = False
    cancel_sent = False
    in_precreate = False
    in_commit = False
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

        in_finalize = in_precreate or in_commit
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
            message = message_cls.model_validate_json(line)
            verify_identity_fn(message, owner_kind, identity_attempt, operation_id)

            if message.type == "hello":
                if accept_sent:
                    raise Problem("invalid_handshake", f"收到重复{engine_label}引擎握手", 409)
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
                    if message.phase == "precreate_intent" and message.phase in finalize_phases:
                        in_precreate = True
                    elif message.phase in finalize_phases:
                        in_commit = True
                    elif message.phase == "uploading_chunks":
                        in_precreate = False
                    if is_dir:
                        store.baidu_event_directory(original, message)
                    else:
                        store.baidu_event(original, message)
            elif message.result_path != execution["result_path"]:
                raise Problem("invalid_result_path", f"{engine_label}结果路径不属于本次执行", 409)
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
            result = read_result_fn(attempt, owner_kind)
        except Problem:
            result, error = None, "invalid_result"
    fault("after_result_before_commit")

    finish_exited_fn(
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
