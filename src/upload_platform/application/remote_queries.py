import json
import math
from pathlib import Path
import time
import threading
from uuid import UUID
from weakref import WeakValueDictionary

from sqlalchemy import insert, select, update

from upload_platform.adapters.bilibili.protocol import Message, verify_identity
from upload_platform.adapters.gdrive.protocol import GDRIVE_REMOTE_FS_ID_PATTERN
from upload_platform.application.contracts import Empty, CollectionCandidate
from upload_platform.application.service import task_state
from upload_platform.domain.core import Problem, uid
from upload_platform.infrastructure import database as db
from upload_platform.infrastructure.windows import (
    EngineImageBusy,
    ProcessNotStarted,
    JobHost,
    boot_id,
    stop_verified,
)


_UNSET = object()


class RemoteQueries:
    def __init__(self, service):
        self.service, self.database = service, service.database
        self.lock = threading.RLock()
        self._owner_locks: WeakValueDictionary[str, threading.RLock] = WeakValueDictionary()

    def _owner_lock(self, key: str) -> threading.RLock:
        with self.lock:
            return self._owner_locks.setdefault(key, threading.RLock())

    @staticmethod
    def _check_baidu_account_queryable(conn, account: dict, expected_uid: str | None) -> None:
        label = "Google Drive" if account.get("platform") == "gdrive" else "百度"
        if not account["enabled"]:
            raise Problem("account_disabled", f"目标{label}账号已禁用", 409)
        if (
            not account.get("remote_user_id")
            or not account.get("credential_reference")
            or account["remote_user_id"] != expected_uid
        ):
            raise Problem("invalid_account", f"目标{label}账号凭据或账号标识不可用", 409)
        if db.one(
            conn,
            select(db.account_maintenance).where(
                db.account_maintenance.c.account_id == account["id"],
                db.account_maintenance.c.status.in_(
                    ["WAITING", "READY", "STARTING", "RUNNING", "VERIFYING", "UNCERTAIN"]
                ),
            ),
        ):
            raise Problem("maintenance_active", "账号维护期间不能启动远端查询", 409)
        blocks = set(
            conn.scalars(
                select(db.account_blocks.c.reason).where(
                    db.account_blocks.c.account_id == account["id"],
                    db.account_blocks.c.reason.in_(["credential_invalid", "credential_unverified"]),
                )
            )
        )
        if "credential_invalid" in blocks:
            raise Problem("credential_invalid", f"{label}账号登录已失效，请重新授权", 409)
        if "credential_unverified" in blocks:
            raise Problem(
                "credential_unverified", f"{label}账号凭据尚未核实，请等待核验或重新授权", 409
            )

    def _resolve_gdrive_query_file_id(
        self,
        *,
        owner_kind: str,
        owner_row: dict,
        receipt: dict | None = None,
        engine_op: dict | None = None,
    ) -> str:
        from upload_platform.adapters.gdrive.runtime import inspect_operation

        candidate = None
        if owner_kind == "task":
            ev = (
                receipt["evidence"] if receipt and isinstance(receipt.get("evidence"), dict) else {}
            )
            if isinstance(ev.get("remote_fs_id"), str):
                candidate = ev["remote_fs_id"].strip()
        else:
            if isinstance(owner_row.get("remote_fs_id"), str) and owner_row["remote_fs_id"].strip():
                candidate = owner_row["remote_fs_id"].strip()
            elif isinstance((owner_row.get("evidence") or {}).get("remote_fs_id"), str):
                candidate = owner_row["evidence"]["remote_fs_id"].strip()

        if not candidate and engine_op is not None:
            inspected = inspect_operation(self.database.config, engine_op["id"])
            if isinstance(inspected, dict) and inspected.get("found"):
                op_rec = inspected.get("operation") or {}
                cp_rec = inspected.get("upload_checkpoint") or {}
                rc = op_rec.get("receipt") or (
                    cp_rec.get("receipt") if isinstance(cp_rec, dict) else None
                )
                if isinstance(rc, dict) and isinstance(rc.get("remote_fs_id"), str):
                    candidate = rc["remote_fs_id"].strip()
                elif (
                    owner_kind == "directory_operation"
                    and isinstance(op_rec.get("segments"), list)
                    and op_rec["segments"]
                ):
                    expected_segs = len([s for s in owner_row["remote_path"].split("/") if s])
                    if len(op_rec["segments"]) == expected_segs and isinstance(
                        op_rec["segments"][-1], dict
                    ):
                        last_seg = op_rec["segments"][-1]
                        candidate = last_seg.get("resolved_folder_id") or last_seg.get(
                            "preallocated_file_id"
                        )
                if not candidate:
                    candidate = op_rec.get("preallocated_file_id") or (
                        cp_rec.get("preallocated_file_id") if isinstance(cp_rec, dict) else None
                    )

        if (
            not candidate
            and owner_kind == "directory_operation"
            and owner_row.get("parent_operation_id") is None
        ):
            candidate = owner_row["snapshot"]["target"]["options"].get("remote_directory_id")

        if (
            not isinstance(candidate, str)
            or not candidate.strip()
            or candidate.strip() == "root"
            or not GDRIVE_REMOTE_FS_ID_PATTERN.fullmatch(candidate.strip())
        ):
            raise Problem(
                "query_evidence_missing",
                "本次 Google Drive 操作尚未绑定远端对象 ID，请核验或人工处置",
                409,
            )
        return candidate.strip()

    def prepare(self, task_id, *, conn=None, task=None, attempt=None, receipt=_UNSET):
        def load(active_conn):
            row = task if task is not None else db.get(active_conn, db.tasks, task_id)
            platform = row["snapshot"]["target"]["platform"]
            self.database.config.require_engine(platform)
            if platform in ("baidu", "gdrive"):
                if row["status"] not in ("SUCCEEDED", "UNCERTAIN"):
                    raise Problem("query_not_applicable", "仅查询网盘已成功或结果不明的任务", 409)
                if not row["current_attempt_id"]:
                    raise Problem("exit_unconfirmed", "任务尚未执行完成，无法远端查询", 409)
                att = (
                    attempt
                    if attempt is not None
                    else db.get(active_conn, db.attempts, row["current_attempt_id"])
                )
                if not att["exit_confirmed"]:
                    raise Problem("exit_unconfirmed", "需先确认旧执行进程树退出", 409)
                account = db.get(active_conn, db.accounts, row["account_id"])
                self._check_baidu_account_queryable(
                    active_conn, account, row["snapshot"]["target"].get("expected_uid")
                )
                rc = (
                    receipt
                    if receipt is not _UNSET
                    else db.one(
                        active_conn, select(db.receipts).where(db.receipts.c.task_id == task_id)
                    )
                )
                eng_op = (
                    db.one(
                        active_conn,
                        select(db.engine_operations).where(
                            db.engine_operations.c.task_id == row["id"],
                            db.engine_operations.c.submission_round == row["submission_round"],
                        ),
                    )
                    if platform == "gdrive"
                    else None
                )
                return row, platform, att, rc, account, eng_op
            if platform != "bilibili" or row["status"] not in ("SUCCEEDED", "UNCERTAIN"):
                raise Problem("query_not_applicable", "仅查询已受理或结果不明的远端任务", 409)
            att = (
                attempt
                if attempt is not None
                else db.get(active_conn, db.attempts, row["current_attempt_id"])
            )
            if not att["exit_confirmed"]:
                raise Problem("exit_unconfirmed", "需先确认旧执行进程树退出", 409)
            rc = (
                receipt
                if receipt is not _UNSET
                else db.one(
                    active_conn, select(db.receipts).where(db.receipts.c.task_id == task_id)
                )
            )
            account = db.get(active_conn, db.accounts, row["account_id"])
            return row, platform, att, rc, account, None

        if conn is not None:
            task, platform, attempt, receipt, account, eng_op = load(conn)
        else:
            with self.database.read() as read_conn:
                task, platform, attempt, receipt, account, eng_op = load(read_conn)
        if platform == "baidu":
            engine = self.database.config.baidu
            if engine is None:
                raise Problem("engine_not_configured", "尚未配置百度网盘引擎", 409)
            if engine.capabilities().get("supervised_exec") is not True:
                raise Problem("engine_incompatible", "当前百度引擎不支持受监督远端查询", 409)
            remote_path = task["snapshot"].get("remote_path")
            if not isinstance(remote_path, str) or not remote_path.startswith("/"):
                raise Problem("query_evidence_missing", "任务缺少冻结的百度目标路径", 409)
            return (
                task,
                account,
                engine,
                [remote_path],
                {"platform": "baidu", "remote_path": remote_path},
            )
        if platform == "gdrive":
            engine = self.database.config.gdrive
            if engine is None:
                raise Problem("engine_not_configured", "尚未配置 Google Drive 引擎", 409)
            if engine.capabilities().get("supervised_exec") is not True:
                raise Problem(
                    "engine_incompatible", "当前 Google Drive 引擎不支持受监督远端查询", 409
                )
            oauth_status = engine.oauth_client_status()
            if oauth_status is not None:
                raise Problem(oauth_status, "Google Drive OAuth 客户端配置缺失或无效", 409)
            file_id = self._resolve_gdrive_query_file_id(
                owner_kind="task", owner_row=task, receipt=receipt, engine_op=eng_op
            )
            remote_path = task["snapshot"].get("remote_path") or ""
            return (
                task,
                account,
                engine,
                [file_id],
                {"platform": "gdrive", "file_id": file_id, "remote_path": remote_path},
            )
        evidence = receipt["evidence"] if receipt and isinstance(receipt["evidence"], dict) else {}
        keys = evidence.get("video_keys")
        if not keys:
            # Read only this execution's fixed journal files; never use title similarity.
            directory = Path(attempt["execution"]["result_path"]).parent
            previous = None
            transitions = {
                None: {"request_accepted"},
                "request_accepted": {"uploading"},
                "uploading": {"waiting_submit"},
                "waiting_submit": {"submit_intent"},
            }
            for sequence in range(1, 5):
                path = directory / f"event-{sequence:06}.json"
                try:
                    if path.resolve() != path.absolute() or path.stat().st_size > 1024 * 1024:
                        raise ValueError()
                    event = Message.model_validate_json(path.read_bytes())
                    verify_identity(event, attempt)
                    if event.sequence != sequence or event.phase not in transitions.get(
                        previous, set()
                    ):
                        raise ValueError()
                    previous = event.phase
                    if event.phase == "submit_intent":
                        keys = event.details.get("video_keys")
                except (OSError, ValueError):
                    break
        if (
            not keys
            or not isinstance(keys, list)
            or any(not isinstance(x, str) or not x or len(x) > 512 for x in keys)
        ):
            raise Problem(
                "query_evidence_missing", "没有可关联本次稿件的远端视频键，请人工核验", 409
            )
        engine = self.database.config.bilibili
        if engine is None or engine.build_id != attempt["execution"]["engine_build_id"]:
            raise Problem("engine_incompatible", "本次执行的引擎版本不可用", 409)
        return task, account, engine, keys, evidence

    def prepare_directory(self, operation_id, *, conn=None, op=None, attempt=None):
        def load(active_conn):
            row = (
                op if op is not None else db.get(active_conn, db.directory_operations, operation_id)
            )
            platform = row["snapshot"]["target"]["platform"]
            self.database.config.require_engine(platform)
            if platform not in ("baidu", "gdrive") or row["status"] not in (
                "SUCCEEDED",
                "UNCERTAIN",
            ):
                raise Problem("query_not_applicable", "仅查询网盘已成功或结果不明的目录操作", 409)
            if not row["current_attempt_id"]:
                raise Problem("exit_unconfirmed", "目录操作尚未执行完成，无法远端查询", 409)
            att = (
                attempt
                if attempt is not None
                else db.get(active_conn, db.directory_attempts, row["current_attempt_id"])
            )
            if not att["exit_confirmed"]:
                raise Problem("exit_unconfirmed", "需先确认旧目录执行进程树退出", 409)
            account = db.get(active_conn, db.accounts, row["account_id"])
            self._check_baidu_account_queryable(
                active_conn, account, row["snapshot"]["target"].get("expected_uid")
            )
            eng_op = (
                db.one(
                    active_conn,
                    select(db.engine_operations).where(
                        db.engine_operations.c.directory_operation_id == row["id"],
                        db.engine_operations.c.submission_round == row["submission_round"],
                    ),
                )
                if platform == "gdrive"
                else None
            )
            return row, platform, account, eng_op

        if conn is not None:
            op, platform, account, eng_op = load(conn)
        else:
            with self.database.read() as read_conn:
                op, platform, account, eng_op = load(read_conn)
        if platform == "gdrive":
            engine = self.database.config.gdrive
            if engine is None:
                raise Problem("engine_not_configured", "尚未配置 Google Drive 引擎", 409)
            if engine.capabilities().get("supervised_exec") is not True:
                raise Problem(
                    "engine_incompatible", "当前 Google Drive 引擎不支持受监督远端查询", 409
                )
            oauth_status = engine.oauth_client_status()
            if oauth_status is not None:
                raise Problem(oauth_status, "Google Drive OAuth 客户端配置缺失或无效", 409)
            file_id = self._resolve_gdrive_query_file_id(
                owner_kind="directory_operation", owner_row=op, engine_op=eng_op
            )
            return (
                op,
                account,
                engine,
                {"platform": "gdrive", "file_id": file_id, "remote_path": op["remote_path"]},
            )

        engine = self.database.config.baidu
        if engine is None:
            raise Problem("engine_not_configured", "尚未配置百度网盘引擎", 409)
        if engine.capabilities().get("supervised_exec") is not True:
            raise Problem("engine_incompatible", "当前百度引擎不支持受监督远端查询", 409)
        return op, account, engine, {"platform": "baidu", "remote_path": op["remote_path"]}

    def query(self, task_id, key, candidate: CollectionCandidate | None = None):
        try:
            str(UUID(key))
        except (ValueError, TypeError, AttributeError) as exc:
            raise Problem("invalid_key", "修改请求必须提供 UUID Idempotency-Key", 400) from exc
        with self._owner_lock("task:" + task_id):
            with self.database.read() as conn:
                task = db.get(conn, db.tasks, task_id)
            if task["snapshot"]["target"]["platform"] in ("baidu", "gdrive"):
                if candidate is not None:
                    raise Problem("candidate_not_applicable", "网盘任务不支持合集候选核验", 409)
                return self._query_baidu_owner("task", task_id, key)
            return self._query(task_id, key, candidate)

    def query_directory(self, operation_id, key):
        with self._owner_lock("directory_operation:" + operation_id):
            return self._query_baidu_owner("directory_operation", operation_id, key)

    def _query_baidu_owner(self, owner_kind: str, owner_id: str, key: str):
        is_dir = owner_kind == "directory_operation"
        table = db.directory_operations if is_dir else db.tasks
        id_col = (
            db.remote_queries.c.directory_operation_id if is_dir else db.remote_queries.c.task_id
        )

        def prepare_owner():
            if is_dir:
                return self.prepare_directory(owner_id)
            task, account, engine, _, evidence = self.prepare(owner_id)
            return task, account, engine, evidence

        def create(conn, prepared):
            owner_row, account, engine, target_info = prepared
            platform = target_info["platform"]
            current_owner = db.get(conn, table, owner_id)
            if current_owner["version"] != owner_row["version"]:
                raise Problem("version_conflict", "目标状态或版本已经变化", 409)
            current_account = db.get(conn, db.accounts, account["id"])
            if not current_account["enabled"] or any(
                current_account[name] != account[name]
                for name in ("remote_user_id", "credential_reference", "version")
            ):
                raise Problem("version_conflict", "查询账号已经变化或被禁用", 409)
            self._check_baidu_account_queryable(conn, current_account, account["remote_user_id"])
            identifier, at = uid(), self.service.clock()
            latest = db.one(
                conn,
                select(db.remote_queries)
                .where(id_col == owner_id)
                .order_by(db.remote_queries.c.generation.desc())
                .limit(1),
            )
            generation = latest["generation"] + 1 if latest else 1
            directory = self.database.config.data_dir / "queries" / identifier
            if platform == "gdrive":
                req_payload = {
                    "protocol_version": 1,
                    "operation_id": identifier,
                    "result_path": str(directory / "result.json"),
                    "expected_uid": account["remote_user_id"],
                    "credential_reference": account["credential_reference"],
                    "file_id": target_info["file_id"],
                }
                job_prefix = "GDriveStat"
            else:
                req_payload = {
                    "protocol_version": 1,
                    "operation_id": identifier,
                    "result_path": str(directory / "result.json"),
                    "expected_uid": account["remote_user_id"],
                    "credential_reference": account["credential_reference"],
                    "path": target_info["remote_path"],
                }
                job_prefix = "BaiduStat"
            execution = {
                "platform": platform,
                "owner_kind": owner_kind,
                "remote_path": target_info.get("remote_path"),
                "boot_id": boot_id(),
                "job_name": f"Local\\UploadPlatform-{job_prefix}-{identifier}",
                "result_path": str(directory / "result.json"),
                "stderr_path": str(directory / "stderr.log"),
                "engine_build_id": engine.build_id,
                "owner_version": owner_row["version"],
                "request": req_payload,
            }
            conn.execute(
                insert(db.remote_queries).values(
                    id=identifier,
                    account_id=account["id"],
                    task_id=None if is_dir else owner_id,
                    directory_operation_id=owner_id if is_dir else None,
                    status="STARTING",
                    generation=generation,
                    execution=execution,
                    started_at=at,
                )
            )
            return {"query_id": identifier}

        scope_prefix = "directory-remote-query:" if is_dir else "remote-query:"
        _, reserved = self.service.mutate(
            scope_prefix + owner_id,
            key,
            Empty(),
            prepare_owner,
            create,
            201,
        )
        with self.database.read() as conn:
            operation = db.get(conn, db.remote_queries, reserved["query_id"])
        execution = operation["execution"]
        if operation["status"] == "FINISHED":
            return 200, operation
        if execution.get("exit_confirmed") is True:
            return self._finish_exited_baidu(operation["id"])
        recovering = bool(execution.get("launch_claimed"))
        q_platform = execution.get("platform", "baidu")
        engine = (
            self.database.config.gdrive if q_platform == "gdrive" else self.database.config.baidu
        )
        if recovering:
            proof, _ = stop_verified(execution)
            if not proof:
                raise Problem("query_exit_unconfirmed", "原查询进程树退出未确认", 409, reserved)
        with self.database.transaction() as conn:
            current = db.get(conn, db.remote_queries, operation["id"])
            if current["status"] == "FINISHED":
                return 200, current
            if current["execution"].get("launch_claimed") and not recovering:
                raise Problem("query_pending", "查询已被领取", 409)
            execution = {
                **current["execution"],
                "launch_claimed": True,
                **({"exit_confirmed": True} if recovering else {}),
            }
            conn.execute(
                update(db.remote_queries)
                .where(db.remote_queries.c.id == operation["id"])
                .values(execution=execution)
            )

        def persist(value):
            with self.database.transaction() as conn:
                conn.execute(
                    update(db.remote_queries)
                    .where(
                        db.remote_queries.c.id == operation["id"],
                        db.remote_queries.c.status != "FINISHED",
                    )
                    .values(execution=value, status="RUNNING")
                )

        q_label = "Google Drive " if q_platform == "gdrive" else "百度"
        q_timeout = getattr(
            self.database.config,
            "gdrive_query_timeout" if q_platform == "gdrive" else "baidu_query_timeout",
            60,
        )
        host = None
        try:
            if not recovering:
                host = self._launch(operation, execution, persist, engine, "supervised-stat")
                stdin_req = {
                    **execution["request"],
                    "state_root": str(engine.state_root),
                }
                if q_platform == "gdrive":
                    stdin_req["oauth_client_file"] = str(engine.oauth_client_file)
                    stdin_req["proxy_url"] = engine.proxy_url
                host.send(stdin_req)
                deadline = time.monotonic() + q_timeout
                while (not host.exited() or host.active_count()) and time.monotonic() < deadline:
                    time.sleep(0.05)
                if not host.exited() or host.active_count():
                    if not host.stop():
                        raise Problem("query_exit_unconfirmed", f"{q_label}查询进程树尚未退出", 409)
                execution = {**host.execution, "exit_confirmed": True}
            persist(execution)
        except Problem:
            raise
        except Exception as exc:
            if host is not None:
                try:
                    if (host.exited() and not host.active_count()) or host.stop():
                        persist({**host.execution, "exit_confirmed": True})
                        return self._finish_exited_baidu(operation["id"])
                except Exception:
                    pass
            raise Problem(
                "query_exit_unconfirmed", f"{q_label}查询退出未确认，账号维护保持等待", 409
            ) from exc
        finally:
            if host:
                host.close()
        self.service.fault("query_exit_confirmed")
        return self._finish_exited_baidu(operation["id"])

    def _launch(self, operation, execution, persist, engine, subcommand):
        try:
            if engine is None or engine.build_id != execution["engine_build_id"]:
                raise Problem("engine_incompatible", "原查询引擎版本不可用", 409)
            try:
                Path(execution["result_path"]).parent.mkdir(parents=True, exist_ok=False)
            except OSError as exc:
                raise ProcessNotStarted(exc.errno, str(exc)) from exc
            return JobHost(
                execution,
                persist,
                command=[*engine.command, subcommand],
                classify_start=True,
                isolation=self.database.config.isolation,
            )
        except (ProcessNotStarted, Problem) as exc:
            if isinstance(exc, Problem) and exc.code not in (
                "invalid_engine_command",
                "engine_incompatible",
            ):
                raise
            incompatible = isinstance(exc, Problem) and exc.code == "engine_incompatible"
            reason = (
                getattr(exc, "winerror", None)
                or getattr(exc, "errno", None)
                or "invalid_engine_command"
            )
            with self.database.transaction() as conn:
                current = db.get(conn, db.remote_queries, operation["id"])
                if (
                    current["status"] == "STARTING"
                    and current["generation"] == operation["generation"]
                    and current["execution"] == execution
                    and execution.get("launch_claimed")
                    and not execution.get("pid")
                ):
                    conn.execute(
                        update(db.remote_queries)
                        .where(db.remote_queries.c.id == operation["id"])
                        .values(
                            status="FINISHED",
                            error="engine_incompatible"
                            if incompatible
                            else f"query_launch_failed:{reason}",
                            ended_at=self.service.clock(),
                        )
                    )
            if incompatible:
                raise
            if isinstance(exc, EngineImageBusy):
                raise Problem("engine_unavailable", "引擎暂不可用，正在等待自动恢复", 409) from exc
            raise Problem("query_launch_failed", "无法启动远端查询进程", 503) from exc

    def _query(self, task_id, key, candidate=None):
        # Reserve a durable account operation before any credential process can be started.
        def create(conn, prepared):
            task, account, engine, keys, evidence = prepared
            if candidate:
                job = db.one(
                    conn, select(db.collection_jobs).where(db.collection_jobs.c.task_id == task_id)
                )
                if not job or job["state"] != "needs_id":
                    raise Problem(
                        "candidate_not_applicable", "仅可为待核对编号的原稿件提供候选", 409
                    )
                evidence = {**evidence, "aid": candidate.aid}
            if db.get(conn, db.tasks, task_id)["version"] != task["version"]:
                raise Problem("version_conflict", "任务状态或版本已经变化", 409)
            current_account = db.get(conn, db.accounts, account["id"])
            if any(
                current_account[name] != account[name]
                for name in ("remote_user_id", "credential_reference", "version")
            ):
                raise Problem("version_conflict", "查询账号已经变化", 409)
            if db.one(
                conn,
                select(db.account_maintenance).where(
                    db.account_maintenance.c.account_id == account["id"],
                    db.account_maintenance.c.status.in_(
                        ["WAITING", "READY", "STARTING", "RUNNING", "VERIFYING", "UNCERTAIN"]
                    ),
                ),
            ):
                raise Problem("maintenance_active", "账号维护期间不能启动普通查询", 409)
            identifier, at = uid(), self.service.clock()
            latest = db.one(
                conn,
                select(db.remote_queries)
                .where(db.remote_queries.c.task_id == task_id)
                .order_by(db.remote_queries.c.generation.desc())
                .limit(1),
            )
            generation = latest["generation"] + 1 if latest else 1
            directory = self.database.config.data_dir / "queries" / identifier
            execution = {
                "boot_id": boot_id(),
                "job_name": "Local\\UploadPlatform-Query-" + identifier,
                "result_path": str(directory / "result.json"),
                "stderr_path": str(directory / "stderr.log"),
                "engine_build_id": engine.build_id,
                "task_version": task["version"],
                "request": {
                    "protocol_version": 1,
                    "operation_id": identifier,
                    "state_root": str(engine.state_root),
                    "result_path": str(directory / "result.json"),
                    "expected_mid": account["remote_user_id"],
                    "credential_reference": account["credential_reference"],
                    "aid": evidence.get("aid"),
                    "bvid": evidence.get("bvid"),
                    "video_keys": keys,
                    "window_start": max(0, int(task["created_at"]) - 60),
                    "window_end": int(at) + 60,
                },
            }
            conn.execute(
                insert(db.remote_queries).values(
                    id=identifier,
                    account_id=account["id"],
                    task_id=task_id,
                    status="STARTING",
                    generation=generation,
                    execution=execution,
                    started_at=at,
                )
            )
            return {"query_id": identifier}

        _, reserved = self.service.mutate(
            ("collection-verify:" if candidate else "remote-query:") + task_id,
            key,
            candidate or Empty(),
            lambda: self.prepare(task_id),
            create,
            201,
        )
        with self.database.read() as conn:
            operation = db.get(conn, db.remote_queries, reserved["query_id"])
        execution = operation["execution"]
        if operation["status"] == "FINISHED":
            return 200, operation
        if execution.get("exit_confirmed") is True:
            return self._finish_exited(operation["id"])
        recovering = bool(execution.get("launch_claimed"))
        engine = self.database.config.bilibili
        if recovering:
            proof, _ = stop_verified(execution)
            if not proof:
                raise Problem("query_exit_unconfirmed", "原查询进程树退出未确认", 409, reserved)
            execution = {**execution, "exit_confirmed": True}
        with self.database.transaction() as conn:
            current = db.get(conn, db.remote_queries, operation["id"])
            if current["status"] == "FINISHED":
                return 200, current
            if current["execution"].get("launch_claimed") and not recovering:
                raise Problem("query_pending", "查询已被领取", 409)
            execution = {**execution, "launch_claimed": True}
            conn.execute(
                update(db.remote_queries)
                .where(db.remote_queries.c.id == operation["id"])
                .values(execution=execution)
            )

        def persist(value):
            with self.database.transaction() as conn:
                conn.execute(
                    update(db.remote_queries)
                    .where(
                        db.remote_queries.c.id == operation["id"],
                        db.remote_queries.c.status != "FINISHED",
                    )
                    .values(execution=value, status="RUNNING")
                )

        host = None
        try:
            if not recovering:
                host = self._launch(operation, execution, persist, engine, "query")
                host.send(execution["request"])
                deadline = time.monotonic() + 100
                while (not host.exited() or host.active_count()) and time.monotonic() < deadline:
                    time.sleep(0.05)
                if not host.exited() or host.active_count():
                    if not host.stop():
                        raise Problem("query_exit_unconfirmed", "查询进程树尚未退出", 409)
                execution = {**host.execution, "exit_confirmed": True}
            persist(execution)
        except (OSError, ValueError, KeyError) as exc:
            raise Problem(
                "query_exit_unconfirmed", "查询退出未确认，账号维护保持等待", 409
            ) from exc
        finally:
            if host:
                host.close()
        self.service.fault("query_exit_confirmed")
        return self._finish_exited(operation["id"])

    def recover_exited(self):
        with self.database.read() as conn:
            identifiers = conn.scalars(
                select(db.remote_queries.c.id)
                .where(
                    db.remote_queries.c.status != "FINISHED",
                    db.remote_queries.c.execution["exit_confirmed"].as_boolean().is_(True),
                )
                .order_by(db.remote_queries.c.generation.desc())
            ).all()
        for identifier in identifiers:
            with self.database.read() as conn:
                op = db.get(conn, db.remote_queries, identifier)
            if op["execution"].get("platform") in ("baidu", "gdrive"):
                self._finish_exited_baidu(identifier)
            else:
                self._finish_exited(identifier)

    @staticmethod
    def _read_gdrive_result(operation, queried_at: float):
        execution = operation["execution"]
        try:
            path = Path(execution["result_path"])
            if str(path.resolve()).casefold() != str(path.absolute()).casefold() or (
                path.stat().st_size > 65536
            ):
                raise ValueError()
            candidate = json.loads(path.read_text(encoding="utf-8"))
            if (
                not isinstance(candidate, dict)
                or type(candidate.get("protocol_version")) is not int
                or candidate["protocol_version"] != 1
                or candidate.get("operation_id") != operation["id"]
                or candidate.get("engine_build_id") != execution["engine_build_id"]
            ):
                raise ValueError()
            outcome = candidate.get("outcome")
            if not isinstance(outcome, str):
                raise ValueError()
            if outcome == "succeeded":
                req = execution["request"]
                if (
                    candidate.get("verified_uid") != req["expected_uid"]
                    or candidate.get("file_id") != req["file_id"]
                    or type(candidate.get("exists")) is not bool
                ):
                    raise ValueError()
                item = candidate.get("item")
                if not isinstance(item, dict) or item.get("file_id") != req["file_id"]:
                    raise ValueError()
                exists = candidate["exists"]
                trashed = bool(candidate.get("trashed", False))
                is_dir = item.get("is_dir")
                if is_dir is not None and type(is_dir) is not bool:
                    raise ValueError()
                size = item.get("size")
                if size is not None and (type(size) is not int or size < 0):
                    raise ValueError()
                md5 = item.get("md5")
                parents = item.get("parents")
                if not isinstance(parents, list) or any(not isinstance(p, str) for p in parents):
                    parents = []
                observation = {
                    "platform": "gdrive",
                    "owner_kind": execution["owner_kind"],
                    "verified_uid": candidate["verified_uid"],
                    "path": execution.get("remote_path"),
                    "exists": exists,
                    "trashed": trashed,
                    "is_dir": is_dir if exists or trashed else None,
                    "name": item.get("name") if isinstance(item.get("name"), str) else None,
                    "remote_fs_id": req["file_id"] if (exists or trashed) else None,
                    "size": size,
                    "md5": md5 if isinstance(md5, str) and md5 else None,
                    "parents": parents,
                    "owned_by_me": item.get("owned_by_me")
                    if type(item.get("owned_by_me")) is bool
                    else None,
                    "drive_id": item.get("drive_id")
                    if isinstance(item.get("drive_id"), str)
                    else None,
                    "writable": item.get("writable")
                    if type(item.get("writable")) is bool
                    else None,
                    "queried_at": queried_at,
                    "query_id": operation["id"],
                }
                return observation, None
            err = candidate.get("error")
            code = err.get("code") if isinstance(err, dict) else None
            # 仅明确的用户刷新令牌失效 CREDENTIAL_INVALID 才触发账号阻塞；OAUTH_CLIENT_INVALID 或网络失败不废号
            if code == "CREDENTIAL_INVALID" and outcome == "failed":
                return None, "CREDENTIAL_INVALID"
            return None, "query_failed"
        except (OSError, ValueError, KeyError, RecursionError, OverflowError):
            return None, "query_invalid_or_unavailable"

    @staticmethod
    def _read_baidu_result(operation, queried_at: float):
        execution = operation["execution"]
        try:
            path = Path(execution["result_path"])
            if str(path.resolve()).casefold() != str(path.absolute()).casefold() or (
                path.stat().st_size > 65536
            ):
                raise ValueError()
            candidate = json.loads(path.read_text(encoding="utf-8"))
            if (
                not isinstance(candidate, dict)
                or type(candidate.get("protocol_version")) is not int
                or candidate["protocol_version"] != 1
                or candidate.get("operation_id") != operation["id"]
                or candidate.get("engine_build_id") != execution["engine_build_id"]
            ):
                raise ValueError()
            outcome = candidate.get("outcome")
            if not isinstance(outcome, str):
                raise ValueError()
            if outcome == "succeeded":
                req = execution["request"]
                if (
                    candidate.get("verified_uid") != req["expected_uid"]
                    or candidate.get("path") != req["path"]
                    or type(candidate.get("exists")) is not bool
                ):
                    raise ValueError()
                exists = candidate["exists"]
                item = candidate.get("item")
                if exists:
                    if (
                        not isinstance(item, dict)
                        or item.get("path") != req["path"]
                        or type(item.get("isdir")) is not int
                        or item["isdir"] not in (0, 1)
                        or type(item.get("fs_id")) is not int
                        or item["fs_id"] <= 0
                        or type(item.get("size")) is not int
                        or item["size"] < 0
                    ):
                        raise ValueError()
                    md5 = item.get("md5")
                    observation = {
                        "platform": "baidu",
                        "owner_kind": execution["owner_kind"],
                        "verified_uid": candidate["verified_uid"],
                        "path": candidate["path"],
                        "exists": True,
                        "is_dir": item["isdir"] == 1,
                        "remote_fs_id": str(item["fs_id"]),
                        "size": item["size"],
                        "md5": md5 if isinstance(md5, str) and md5 else None,
                        "queried_at": queried_at,
                        "query_id": operation["id"],
                    }
                else:
                    if item is not None:
                        raise ValueError()
                    observation = {
                        "platform": "baidu",
                        "owner_kind": execution["owner_kind"],
                        "verified_uid": candidate["verified_uid"],
                        "path": candidate["path"],
                        "exists": False,
                        "is_dir": None,
                        "remote_fs_id": None,
                        "size": None,
                        "md5": None,
                        "queried_at": queried_at,
                        "query_id": operation["id"],
                    }
                return observation, None
            err = candidate.get("error")
            code = err.get("code") if isinstance(err, dict) else None
            if code == "CREDENTIAL_INVALID":
                return None, "CREDENTIAL_INVALID"
            return None, "query_failed"
        except (OSError, ValueError, KeyError, RecursionError, OverflowError):
            return None, "query_invalid_or_unavailable"

    def _finish_exited_baidu(self, identifier):
        with self.database.read() as conn:
            operation = db.get(conn, db.remote_queries, identifier)
        if operation["status"] == "FINISHED":
            return 200, operation
        execution = operation["execution"]
        if execution.get("exit_confirmed") is not True:
            q_label = "Google Drive " if execution.get("platform") == "gdrive" else "百度"
            raise Problem(
                "query_exit_unconfirmed", f"{q_label}查询退出未确认，账号维护保持等待", 409
            )
        at = self.service.clock()
        if execution.get("platform") == "gdrive":
            observation, error = self._read_gdrive_result(operation, at)
        else:
            observation, error = self._read_baidu_result(operation, at)
        with self.database.transaction() as conn:
            operation = db.get(conn, db.remote_queries, identifier)
            if operation["status"] == "FINISHED":
                return 200, operation
            if error == "CREDENTIAL_INVALID":
                from upload_platform.application.accounts import schedule_renewal

                schedule_renewal(
                    conn,
                    operation["account_id"],
                    {
                        "credential_reference": execution["request"]["credential_reference"],
                        "engine_build_id": execution["engine_build_id"],
                    },
                    at,
                )
            if execution["owner_kind"] == "task":
                task_id = operation["task_id"]
                task = db.get(conn, db.tasks, task_id)
                receipt = db.one(conn, select(db.receipts).where(db.receipts.c.task_id == task_id))
                same_version = task["version"] == execution["owner_version"]
                # 绝不倒改 receipt.evidence，也不因 stat 找到同名文件而自动将 UNCERTAIN 升级为 SUCCEEDED！
                if (
                    receipt
                    and same_version
                    and receipt["query_generation"] < operation["generation"]
                ):
                    values = {
                        "query_started_at": operation["started_at"],
                        "query_generation": operation["generation"],
                        "query_error": error,
                    }
                    if observation is not None:
                        values.update(review_status=observation, last_query_at=at)
                    conn.execute(
                        update(db.receipts)
                        .where(db.receipts.c.id == receipt["id"])
                        .values(**values)
                    )
                db.add_event(
                    conn,
                    task_id,
                    "task.remote_queried",
                    {
                        "query_id": operation["id"],
                        "exists": observation["exists"] if observation else None,
                        "remote_fs_id": observation["remote_fs_id"] if observation else None,
                        "error": error,
                    },
                    task_id=task_id,
                    at=at,
                )
            else:
                dir_id = operation["directory_operation_id"]
                op = db.get(conn, db.directory_operations, dir_id)
                same_version = op["version"] == execution["owner_version"]
                prev_gen = (
                    op["last_observation"].get("generation", 0)
                    if isinstance(op.get("last_observation"), dict)
                    else 0
                )
                # 查询失败保留此前可靠观察；仅当版本一致、查询成功且代次更新时追加最新只读观察（不改 evidence / result_source）
                if observation is not None and same_version and operation["generation"] > prev_gen:
                    conn.execute(
                        update(db.directory_operations)
                        .where(db.directory_operations.c.id == dir_id)
                        .values(
                            last_observation={
                                **observation,
                                "generation": operation["generation"],
                            }
                        )
                    )
                db.add_event(
                    conn,
                    dir_id,
                    "directory_operation.remote_queried",
                    {
                        "query_id": operation["id"],
                        "exists": observation["exists"] if observation else None,
                        "is_dir": observation["is_dir"] if observation else None,
                        "remote_fs_id": observation["remote_fs_id"] if observation else None,
                        "error": error,
                    },
                    directory_operation_id=dir_id,
                    at=at,
                )
            conn.execute(
                update(db.remote_queries)
                .where(db.remote_queries.c.id == operation["id"])
                .values(status="FINISHED", result=observation, error=error, ended_at=at)
            )
            return 200, db.get(conn, db.remote_queries, operation["id"])

    @staticmethod
    def _read_result(operation):
        execution = operation["execution"]
        try:
            path = Path(execution["result_path"])
            if path.resolve() != path.absolute() or path.stat().st_size > 65536:
                raise ValueError()
            candidate = json.loads(path.read_text(encoding="utf-8"))
            if (
                not isinstance(candidate, dict)
                or type(candidate.get("protocol_version")) is not int
                or candidate["protocol_version"] != 1
                or candidate.get("operation_id") != operation["id"]
                or candidate.get("engine_build_id") != execution["engine_build_id"]
            ):
                raise ValueError()
            evidence = candidate.get("evidence")
            if candidate.get("outcome") == "matched":
                if (
                    not isinstance(evidence, dict)
                    or evidence.get("platform") != "bilibili"
                    or evidence.get("verified_mid") != execution["request"]["expected_mid"]
                    or evidence.get("video_keys") != execution["request"]["video_keys"]
                    or evidence.get("query_verified") is not True
                    or type(evidence.get("aid")) is not int
                    or not 0 < evidence["aid"] <= 2**63 - 1
                    or type(evidence.get("queried_at")) not in (int, float)
                    or not math.isfinite(evidence["queried_at"])
                    or type(evidence.get("review_status")) not in (int, str, type(None))
                    or not isinstance(evidence.get("bvid"), (str, type(None)))
                ):
                    raise ValueError()
                for field in ("aid", "bvid"):
                    if execution["request"][field] is not None and execution["request"][
                        field
                    ] != evidence.get(field):
                        raise ValueError()
                result = {
                    name: evidence[name]
                    for name in (
                        "platform",
                        "verified_mid",
                        "aid",
                        "bvid",
                        "video_keys",
                        "query_verified",
                        "review_status",
                        "queried_at",
                    )
                }
                return result, None
            if not isinstance(candidate.get("outcome"), str):
                raise ValueError()
            return None, "query_inconclusive"
        except (OSError, ValueError, KeyError, RecursionError, OverflowError):
            return None, "query_invalid_or_unavailable"

    def _finish_exited(self, identifier):
        with self.database.read() as conn:
            operation = db.get(conn, db.remote_queries, identifier)
        if operation["status"] == "FINISHED":
            return 200, operation
        execution, task_id = operation["execution"], operation["task_id"]
        if execution.get("exit_confirmed") is not True:
            raise Problem("query_exit_unconfirmed", "查询退出未确认，账号维护保持等待", 409)
        result, error = self._read_result(operation)
        with self.database.transaction() as conn:
            operation = db.get(conn, db.remote_queries, identifier)
            if operation["status"] == "FINISHED":
                return 200, operation
            task = db.get(conn, db.tasks, task_id)
            receipt = db.one(conn, select(db.receipts).where(db.receipts.c.task_id == task_id))
            at = self.service.clock()
            accepted_for_collection = False
            same_version = task["version"] == execution["task_version"]
            if (
                receipt
                and receipt["query_generation"] < operation["generation"]
                and (
                    same_version
                    or (
                        receipt["source"] == "bilibili-query"
                        and task["version"] == execution["task_version"] + 1
                    )
                )
            ):
                values = {
                    "query_started_at": operation["started_at"],
                    "query_generation": operation["generation"],
                    "query_error": error,
                }
                if result:
                    accepted_for_collection = True
                    values.update(review_status=result["review_status"], last_query_at=at)
                conn.execute(
                    update(db.receipts).where(db.receipts.c.id == receipt["id"]).values(**values)
                )
            elif result and task["status"] == "UNCERTAIN" and same_version:
                attempt = db.get(conn, db.attempts, task["current_attempt_id"])
                if attempt["exit_confirmed"]:
                    accepted_for_collection = True
                    task_state(
                        conn,
                        task,
                        "SUCCEEDED",
                        at,
                        payload={"source": "bilibili-query", "query_id": operation["id"]},
                    )
                    conn.execute(
                        insert(db.receipts).values(
                            id=uid(),
                            task_id=task_id,
                            attempt_id=attempt["id"],
                            source="bilibili-query",
                            fake=False,
                            evidence=result,
                            review_status=result["review_status"],
                            last_query_at=at,
                            query_started_at=operation["started_at"],
                            query_generation=operation["generation"],
                        )
                    )
            if accepted_for_collection:
                from upload_platform.application.collections import register_receipt

                register_receipt(conn, task, result)
            conn.execute(
                update(db.remote_queries)
                .where(db.remote_queries.c.id == operation["id"])
                .values(status="FINISHED", result=result, error=error, ended_at=at)
            )
            return 200, db.get(conn, db.remote_queries, operation["id"])
