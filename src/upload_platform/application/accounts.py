"""Account maintenance is independent of upload Tasks and never trusts CLI success."""

import json
import os
from pathlib import Path
import threading
import time
from weakref import WeakValueDictionary
from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator
from sqlalchemy import and_, delete, insert, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from upload_platform.adapters.gdrive.protocol import (
    GDRIVE_REMOTE_FS_ID_PATTERN,
    GDRIVE_UID_PATTERN,
)
from upload_platform.application.contracts import Empty, GDRIVE_FOLDER_ID_PATTERN, StrictModel
from upload_platform.domain.core import Problem, uid
from upload_platform.infrastructure import database as db
from upload_platform.infrastructure.windows import (
    JobHost,
    EngineImageBusy,
    ProcessNotStarted,
    boot_id,
    stop_verified,
)


class MaintenanceRequest(StrictModel):
    platform: Literal["bilibili", "baidu", "gdrive"] = "bilibili"
    kind: Literal["login", "validate", "renew"] = "login"
    account_id: str | None = None
    import_file: str | None = None


class ProcessIdentity(StrictModel):
    pid: int = Field(gt=0)
    creation_time: str
    assigned: Literal[True]


class AccountEnabled(StrictModel):
    enabled: bool


class AccountPreferences(StrictModel):
    default_remote_directory: str | None = None
    default_remote_directory_id: str | None = None
    recent_remote_directories: list[str] | None = Field(default=None, max_length=20)

    @model_validator(mode="after")
    def require_at_least_one_field(self):
        if (
            self.default_remote_directory is None
            and self.recent_remote_directories is None
            and "default_remote_directory_id" not in self.model_fields_set
        ):
            raise ValueError("至少需要提供一项远端目录偏好字段")
        return self


ACTIVE = ["WAITING", "READY", "STARTING", "RUNNING", "VERIFYING", "UNCERTAIN"]


def schedule_renewal(conn, account_id, execution, at):
    account = db.get(conn, db.accounts, account_id)
    reference = execution.get("credential_reference")
    if reference != account["credential_reference"]:
        return
    if account["platform"] in ("baidu", "gdrive"):
        # 明确失效取代同一凭据的待核验，旧版本的结果不能影响新登录。
        block = db.account_blocks.c
        conn.execute(
            delete(db.account_blocks).where(
                block.account_id == account_id,
                block.owner == reference,
                block.reason == "credential_unverified",
            )
        )
    if db.one(
        conn,
        select(db.account_blocks).where(
            db.account_blocks.c.account_id == account_id,
            db.account_blocks.c.reason == "credential_invalid",
            db.account_blocks.c.owner == reference,
        ),
    ):
        return
    conn.execute(
        insert(db.account_blocks).values(
            id=uid(),
            account_id=account_id,
            reason="credential_invalid",
            owner=reference,
            created_at=at,
        )
    )
    if account["platform"] in ("baidu", "gdrive"):
        # 百度网盘与 Google Drive 凭据明确失效后立即阻塞新领取，由用户在面板以同一账号重新授权（不发无交互后台 renew）。
        return
    if db.one(
        conn,
        select(db.account_maintenance).where(
            db.account_maintenance.c.account_id == account_id,
            db.account_maintenance.c.status.in_(ACTIVE),
        ),
    ):
        return
    identifier = uid()
    conn.execute(
        insert(db.account_maintenance).values(
            id=identifier,
            platform=account["platform"],
            account_id=account_id,
            kind="renew",
            status="WAITING",
            generation=1,
            expected_mid=account["remote_user_id"],
            old_credential_reference=reference,
            execution={"engine_build_id": execution["engine_build_id"], "automatic": True},
            created_at=at,
            updated_at=at,
        )
    )
    conn.execute(
        insert(db.account_blocks).values(
            id=uid(), account_id=account_id, reason="maintenance", owner=identifier, created_at=at
        )
    )


class Accounts:
    def __init__(self, service):
        self.service = service
        self.database = service.database
        self.lock = threading.RLock()
        self.observers = {}
        self.completions = WeakValueDictionary()
        self.pending = {}

    def observe(self, operation_id):
        """Retain independent Job handles across terminal loss, without killing uploads."""
        import win32api
        import win32event
        import win32job
        from upload_platform.infrastructure.windows import process_creation

        with self.lock:
            if operation_id in self.observers:
                return
            operation = self.get(operation_id)
            execution = operation["execution"]
            if execution.get("exit_confirmed") or not execution.get("assigned"):
                return
            if execution.get("boot_id") != boot_id():
                return
            process = win32api.OpenProcess(0x00100000 | 0x1000, False, execution["pid"])
            try:
                if process_creation(process) != execution["creation_time"]:
                    raise Problem("process_identity_mismatch", "维护进程身份不符", 409)
                job = win32job.OpenJobObject(0x0004, False, execution["job_name"])
            except BaseException:
                process.Close()
                raise
            self.observers[operation_id] = (process, job)

        def watch():
            try:
                while (
                    win32event.WaitForSingleObject(process, 0) != win32event.WAIT_OBJECT_0
                    or win32job.QueryInformationJobObject(
                        job, win32job.JobObjectBasicAccountingInformation
                    )["ActiveProcesses"]
                ):
                    time.sleep(0.1)
                with self.database.transaction() as conn:
                    current = db.get(conn, db.account_maintenance, operation_id)
                    if current["execution"].get("creation_time") == execution["creation_time"]:
                        conn.execute(
                            update(db.account_maintenance)
                            .where(db.account_maintenance.c.id == operation_id)
                            .values(execution={**current["execution"], "exit_confirmed": True})
                        )
            finally:
                process.Close()
                job.Close()
                with self.lock:
                    self.observers.pop(operation_id, None)

        threading.Thread(target=watch, daemon=True).start()

    def recover_observers(self):
        import pywintypes

        with self.database.read() as conn:
            operations = db.many(
                conn,
                select(db.account_maintenance).where(db.account_maintenance.c.status.in_(ACTIVE)),
            )
        for operation in operations:
            try:
                self.observe(operation["id"])
            except (OSError, pywintypes.error, Problem):
                pass  # Keep the persisted pause; an unreadable identity is never exit proof.

    def deployment_with_capabilities(self, platform: str = "bilibili"):
        self.database.config.require_engine(platform)
        if platform == "bilibili":
            engine = self.database.config.bilibili
            if engine is None:
                raise Problem("engine_not_configured", "尚未配置 Bilibili 引擎", 409)
            return engine, engine.capabilities()
        if platform == "baidu":
            engine = self.database.config.baidu
            if engine is None:
                raise Problem("engine_not_configured", "尚未配置百度网盘引擎", 409)
            return engine, engine.capabilities()
        if platform == "gdrive":
            engine = self.database.config.gdrive
            if engine is None:
                raise Problem("engine_not_configured", "尚未配置 Google Drive 引擎", 409)
            caps = engine.capabilities()
            oauth_status = engine.oauth_client_status()
            if oauth_status is not None:
                raise Problem(
                    oauth_status,
                    "Google Drive OAuth 客户端配置缺失或无效，请核对私有配置文件",
                    409,
                )
            return engine, caps
        raise Problem("unsupported_platform", f"不支持平台维护操作: {platform}", 409)

    def deployment(self, platform: str = "bilibili"):
        return self.deployment_with_capabilities(platform)[0]

    def run_automatic_once(self, pool=None):
        import pywintypes

        for identifier, future in list(self.pending.items()):
            if future.done():
                del self.pending[identifier]
                future.result()
        if len(self.pending) >= 2:
            return
        self.startup_validate(retries_only=True)
        with self.database.read() as conn:
            operations = db.many(
                conn,
                select(db.account_maintenance)
                .where(
                    db.account_maintenance.c.kind.in_(["renew", "validate"]),
                    db.account_maintenance.c.status.in_(ACTIVE),
                )
                .order_by(
                    db.account_maintenance.c.status != "WAITING",
                    db.account_maintenance.c.updated_at,
                ),
            )
        for operation in operations:
            identifier = operation["id"]
            if not operation["execution"].get("automatic") or identifier in self.pending:
                continue
            if operation["status"] != "WAITING":
                owner = operation["execution"].get("coordinator_pid")
                if (
                    owner
                    and owner != os.getpid()
                    and operation["execution"].get("boot_id") == boot_id()
                ):
                    import win32api
                    import win32event
                    from upload_platform.infrastructure.windows import process_creation

                    try:
                        handle = win32api.OpenProcess(0x00100000 | 0x1000, False, owner)
                    except (OSError, pywintypes.error) as exc:
                        if getattr(exc, "winerror", None) != 87:
                            continue
                    else:
                        try:
                            if (
                                process_creation(handle)
                                == operation["execution"].get("coordinator_creation_time")
                                and win32event.WaitForSingleObject(handle, 0)
                                != win32event.WAIT_OBJECT_0
                            ):
                                continue
                        finally:
                            handle.Close()
                started = None
            else:
                if self.database.config.engine_reason(operation["platform"]):
                    continue
                try:
                    started = self.start(identifier, uid())[1]
                except Problem as exc:
                    if exc.code == "engine_unavailable":
                        continue
                    if exc.code in (
                        "engine_incompatible",
                        "engine_not_configured",
                        "oauth_client_not_configured",
                        "oauth_client_invalid",
                    ):
                        self._unstarted(operation, "WAITING", exc.code)
                    elif exc.code not in ("maintenance_waiting", "maintenance_already_started"):
                        raise
                    continue
                except OSError as exc:
                    self._unstarted(operation, "WAITING", f"maintenance_prepare:{exc.errno}")
                    continue
            if pool is None:
                self._automatic(operation, started)
                return
            self.pending[identifier] = pool.submit(self._automatic, operation, started)
            if len(self.pending) >= 2:
                break

    def _retry_validation(self, execution):
        delay = min(30 * 2 ** min(execution.get("retry_count", 0), 5), 900)
        return {**execution, "retry_at": self.service.clock() + delay}

    def _unstarted(self, operation, stage, reason):
        with self.database.transaction() as conn:
            current = db.get(conn, db.account_maintenance, operation["id"])
            ex = current["execution"]
            if (
                current["status"] != stage
                or current["generation"] != operation["generation"]
                or not ex.get("automatic")
                or ex.get("pid")
                or (stage == "STARTING" and ex.get("coordinator_pid") != os.getpid())
                or db.get(conn, db.accounts, current["account_id"])["credential_reference"]
                != current["old_credential_reference"]
            ):
                return
            if reason in (
                "engine_unavailable",
                "oauth_client_not_configured",
                "oauth_client_invalid",
            ):
                ex = self._retry_validation(ex)
            conn.execute(
                update(db.account_maintenance)
                .where(db.account_maintenance.c.id == current["id"])
                .values(
                    status="FAILED", error=reason, execution=ex, updated_at=self.service.clock()
                )
            )
            self._finish_block(
                conn,
                current["account_id"],
                current["id"],
                current["old_credential_reference"],
                False,
            )

    def _automatic(self, operation, started):
        import pywintypes

        if started is None:
            try:
                self.observe(operation["id"])
                self.complete(operation["id"], uid())
            except (OSError, pywintypes.error, Problem):
                # Recovery cannot infer an exit from unavailable process evidence.
                return
            return

        def persist(value):
            self.process(
                operation["id"],
                uid(),
                ProcessIdentity(**{k: value[k] for k in ("pid", "creation_time", "assigned")}),
            )

        try:
            host = JobHost(
                started["execution"],
                persist,
                command=started["command"],
                classify_start=True,
                isolation=self.database.config.isolation,
            )
        except EngineImageBusy:
            self._unstarted(operation, "STARTING", "engine_unavailable")
            return
        except ProcessNotStarted as exc:
            self._unstarted(
                operation, "STARTING", f"maintenance_launch:{exc.winerror or exc.errno}"
            )
            return
        except Problem as exc:
            if exc.code != "invalid_engine_command":
                raise
            self._unstarted(operation, "STARTING", exc.code)
            return
        try:
            host.send(
                self.engine_stdin_payload(
                    operation.get("platform", "bilibili"), started["engine_request"]
                )
            )
            deadline = time.monotonic() + 150
            while (not host.exited() or host.active_count()) and time.monotonic() < deadline:
                time.sleep(0.1)
            if not host.exited() or host.active_count():
                if not host.stop():
                    return
            self.complete(operation["id"], uid(), supervised=host.execution)
        finally:
            host.close()

    def startup_validate(self, *, retries_only=False):
        configured = {
            platform: engine
            for platform, engine in (
                ("bilibili", self.database.config.bilibili),
                ("baidu", self.database.config.baidu),
                ("gdrive", self.database.config.gdrive),
            )
            if engine is not None
            and (platform != "gdrive" or engine.oauth_client_status() is None)
            and not (retries_only and self.database.config.engine_reason(platform))
        }
        if not configured:
            return
        a, b, m = db.accounts.c, db.account_blocks.c, db.account_maintenance.c
        # The current unverified block points to the operation that last checked
        # this credential. No sorting of history, even on long-lived deployments.
        candidates = (
            select(db.accounts, m.execution.label("prior"))
            .select_from(db.accounts)
            .join(
                db.account_blocks,
                and_(
                    b.account_id == a.id,
                    b.owner == a.credential_reference,
                    b.reason == "credential_unverified",
                ),
                isouter=not retries_only,
            )
            .outerjoin(
                db.account_maintenance,
                and_(m.id == b.id, m.account_id == a.id, m.old_credential_reference == b.owner),
            )
            .where(a.platform.in_(configured))
        )
        if retries_only:
            candidates = candidates.where(
                m.execution["retry_at"].as_float() <= self.service.clock()
            )
            with self.database.read() as conn:
                if conn.execute(candidates.limit(1)).first() is None:
                    return
        with self.database.transaction() as conn:
            for account in db.many(conn, candidates):
                platform = account["platform"]
                engine = configured[platform]
                at = self.service.clock()
                prior = account["prior"] or {}
                retry = prior.get("retry_at")
                if retry and at < retry:
                    continue
                if conn.scalar(
                    select(m.id).where(m.account_id == account["id"], m.status.in_(ACTIVE))
                ):
                    continue
                identifier = uid()
                conn.execute(
                    insert(db.account_maintenance).values(
                        id=identifier,
                        platform=platform,
                        account_id=account["id"],
                        kind="validate",
                        status="WAITING",
                        generation=1,
                        expected_mid=account["remote_user_id"],
                        old_credential_reference=account["credential_reference"],
                        execution={
                            "engine_build_id": engine.build_id,
                            "automatic": True,
                            "reason": "credential_retry" if retry else "worker_startup",
                            "retry_count": prior.get("retry_count", 0) + 1 if retry else 0,
                        },
                        created_at=at,
                        updated_at=at,
                    )
                )
                conn.execute(
                    insert(db.account_blocks).values(
                        id=uid(),
                        account_id=account["id"],
                        reason="maintenance",
                        owner=identifier,
                        created_at=at,
                    )
                )

    @staticmethod
    def waiting_reason(conn, account_id):
        if account_id is None:
            return None
        if conn.scalar(
            select(db.collection_jobs.c.id)
            .where(
                db.collection_jobs.c.account_id == account_id,
                db.collection_jobs.c.owner.is_not(None),
            )
            .limit(1)
        ):
            return "正在等待该账号的归集操作退出"
        if conn.scalar(
            select(db.remote_queries.c.id)
            .where(
                db.remote_queries.c.account_id == account_id,
                db.remote_queries.c.status != "FINISHED",
            )
            .limit(1)
        ):
            return "正在等待该账号的查询进程退出"
        # 覆盖文件 Task 与目录操作 DirectoryOperation 共用的全部未释放账号租约
        if conn.scalar(
            select(db.leases.c.id)
            .where(
                db.leases.c.scope == "account:" + account_id,
                db.leases.c.released_at.is_(None),
            )
            .limit(1)
        ):
            return "正在等待该账号的已领取任务及目录操作退出"
        if conn.scalar(
            select(db.leases.c.id)
            .join(db.attempts, db.leases.c.attempt_id == db.attempts.c.id)
            .join(db.tasks, db.attempts.c.task_id == db.tasks.c.id)
            .where(db.tasks.c.account_id == account_id, db.leases.c.released_at.is_(None))
            .limit(1)
        ) or conn.scalar(
            select(db.leases.c.id)
            .join(
                db.directory_attempts,
                db.leases.c.directory_attempt_id == db.directory_attempts.c.id,
            )
            .join(
                db.directory_operations,
                db.directory_attempts.c.operation_id == db.directory_operations.c.id,
            )
            .where(
                db.directory_operations.c.account_id == account_id,
                db.leases.c.released_at.is_(None),
            )
            .limit(1)
        ):
            return "正在等待该账号的已领取任务及目录操作退出"
        return None

    def get(self, operation_id):
        with self.database.read() as conn:
            operation = db.get(conn, db.account_maintenance, operation_id)
            waiting = self.waiting_reason(conn, operation["account_id"]) is not None
            return {**operation, "waiting_for_executions": waiting}

    def create(self, key, body, *, login_session=False):
        def prepare():
            platform = body.platform
            if body.account_id:
                with self.database.read() as conn:
                    account = db.get(conn, db.accounts, body.account_id)
                if account["platform"] not in ("bilibili", "baidu", "gdrive"):
                    raise Problem("invalid_account", "该操作仅用于真实平台账号")
                if "platform" in body.model_fields_set and body.platform != account["platform"]:
                    raise Problem("invalid_account", "请求平台与目标账号所属平台不符", 409)
                platform = account["platform"]
            if body.import_file is not None:
                if platform in ("baidu", "gdrive"):
                    raise Problem(
                        "invalid_import_path", "网盘账号仅支持面板交互授权登录，不支持导入文件"
                    )
                if body.kind != "login" or not Path(body.import_file).is_absolute():
                    raise Problem("invalid_import_path", "仅登录可导入本机绝对路径的凭据文件")
            if platform in ("baidu", "gdrive") and body.kind == "renew":
                raise Problem("unsupported_operation", "网盘账号请通过交互登录完成重新授权", 409)
            engine = self.deployment(platform)
            return platform, engine

        def action(conn, prepared):
            platform, engine = prepared
            account = db.get(conn, db.accounts, body.account_id) if body.account_id else None
            if account and account["platform"] != platform:
                raise Problem("invalid_account", "目标账号平台已变化", 409)
            if not account and body.kind != "login":
                raise Problem("account_required", "验证和续期需要既有账号")
            if not account and db.one(
                conn,
                select(db.account_maintenance).where(
                    db.account_maintenance.c.platform == platform,
                    db.account_maintenance.c.kind == "login",
                    db.account_maintenance.c.expected_mid.is_(None),
                    db.account_maintenance.c.status.in_(ACTIVE),
                ),
            ):
                raise Problem("maintenance_active", "已有待识别账号的登录，请继续原操作", 409)
            if account and db.one(
                conn,
                select(db.account_maintenance).where(
                    db.account_maintenance.c.account_id == account["id"],
                    db.account_maintenance.c.status.in_(ACTIVE),
                ),
            ):
                raise Problem("maintenance_active", "该账号已有维护操作，请继续原操作", 409)
            identifier, at = uid(), self.service.clock()
            pending = (
                []
                if not account
                else [
                    x["id"]
                    for x in db.many(
                        conn,
                        select(db.attempts)
                        .join(db.tasks, db.attempts.c.task_id == db.tasks.c.id)
                        .where(
                            db.tasks.c.account_id == account["id"],
                            db.attempts.c.exit_confirmed.is_(False),
                            db.attempts.c.ended_at.is_(None),
                        ),
                    )
                ]
                + [
                    x["id"]
                    for x in db.many(
                        conn,
                        select(db.directory_attempts)
                        .join(
                            db.directory_operations,
                            db.directory_attempts.c.operation_id == db.directory_operations.c.id,
                        )
                        .where(
                            db.directory_operations.c.account_id == account["id"],
                            db.directory_attempts.c.exit_confirmed.is_(False),
                            db.directory_attempts.c.ended_at.is_(None),
                        ),
                    )
                ]
            )
            record = dict(
                id=identifier,
                platform=platform,
                account_id=body.account_id,
                kind=body.kind,
                status="WAITING",
                generation=1,
                expected_mid=account["remote_user_id"] if account else None,
                old_credential_reference=account["credential_reference"] if account else None,
                execution={
                    "engine_build_id": engine.build_id,
                    "waiting_attempts": pending,
                    "import_file": body.import_file,
                },
                created_at=at,
                updated_at=at,
            )
            if login_session:
                record["execution"]["login_session"] = {
                    "version": 1,
                    "revision": 1,
                    "phase": "queued",
                    "outcome": None,
                    "cancel_requested": False,
                    "error": None,
                }
            conn.execute(insert(db.account_maintenance).values(**record))
            if account:
                conn.execute(
                    insert(db.account_blocks).values(
                        id=uid(),
                        account_id=account["id"],
                        reason="maintenance",
                        owner=identifier,
                        created_at=at,
                    )
                )
            return (
                {"session_id": identifier, "operation_id": identifier} if login_session else record
            )

        return self.service.mutate(
            "account-login-sessions:create" if login_session else "account-maintenance:create",
            key,
            body,
            prepare,
            action,
            202 if login_session else 201,
        )

    def start(self, operation_id, key):
        def prepare():
            operation = self.get(operation_id)
            platform = operation.get("platform", "bilibili")
            return platform, self.deployment(platform)

        def action(conn, prepared):
            platform, engine = prepared
            operation = db.get(conn, db.account_maintenance, operation_id)
            if operation["execution"].get("login_session", {}).get("cancel_requested"):
                raise Problem("login_cancelled", "登录取消已受理", 409)
            if operation["status"] != "WAITING":
                raise Problem("maintenance_already_started", "维护已启动；只能继续核验原操作", 409)
            if operation["execution"]["engine_build_id"] != engine.build_id:
                raise Problem("engine_incompatible", "维护操作固定的引擎版本已不可用", 409)
            reason = self.waiting_reason(conn, operation["account_id"])
            if reason:
                raise Problem("maintenance_waiting", reason, 409)
            directory = self.database.config.data_dir / "maintenance" / operation_id
            directory.mkdir(parents=True, exist_ok=True)
            execution = {
                **operation["execution"],
                "boot_id": boot_id(),
                "job_name": "Local\\UploadPlatform-Maintenance-" + operation_id,
                "result_path": str(directory / "result.json"),
                "stderr_path": str(directory / "stderr.log"),
            }
            import win32api
            from upload_platform.infrastructure.windows import process_creation

            execution.update(
                coordinator_pid=os.getpid(),
                coordinator_creation_time=process_creation(win32api.GetCurrentProcess()),
            )
            conn.execute(
                update(db.account_maintenance)
                .where(db.account_maintenance.c.id == operation_id)
                .values(status="STARTING", execution=execution, updated_at=self.service.clock())
            )
            if platform == "baidu":
                subcmd = (
                    "supervised-login" if operation["kind"] == "login" else "supervised-validate"
                )
                request = dict(
                    protocol_version=1,
                    operation_id=operation_id,
                    state_root=str(engine.state_root),
                    result_path=execution["result_path"],
                    expected_uid=operation["expected_mid"],
                    credential_reference=operation["old_credential_reference"],
                    coordinate_registration=operation["account_id"] is None,
                )
                command = [*engine.command, subcmd]
            elif platform == "gdrive":
                subcmd = (
                    "supervised-login" if operation["kind"] == "login" else "supervised-validate"
                )
                request = dict(
                    protocol_version=1,
                    operation_id=operation_id,
                    state_root=str(engine.state_root),
                    result_path=execution["result_path"],
                    expected_uid=operation["expected_mid"],
                    credential_reference=operation["old_credential_reference"],
                    coordinate_registration=operation["account_id"] is None,
                )
                command = [*engine.command, subcmd]
            else:
                request = dict(
                    protocol_version=1,
                    operation_id=operation_id,
                    state_root=str(engine.state_root),
                    result_path=execution["result_path"],
                    expected_mid=operation["expected_mid"],
                    credential_reference=operation["old_credential_reference"],
                    import_file=operation["execution"].get("import_file"),
                    coordinate_registration=operation["account_id"] is None,
                )
                command = [*engine.command, operation["kind"]]
            return {
                "id": operation_id,
                "execution": execution,
                "command": command,
                "engine_request": request,
            }

        return self.service.mutate(
            "account-maintenance:start:" + operation_id, key, Empty(), prepare, action
        )

    def engine_stdin_payload(self, platform: str, engine_request: dict) -> dict:
        if platform == "gdrive":
            engine = self.deployment("gdrive")
            return {
                **engine_request,
                "oauth_client_file": str(engine.oauth_client_file),
                "proxy_url": engine.proxy_url,
            }
        return engine_request

    def process(self, operation_id, key, body):
        def action(conn, _):
            operation = db.get(conn, db.account_maintenance, operation_id)
            if operation["status"] != "STARTING":
                raise Problem("maintenance_fenced", "维护进程身份已固定", 409)
            execution = {**operation["execution"], **body.model_dump()}
            # Verify ownership while the CLI still holds the suspended process and Job.
            import win32api
            import win32job
            from upload_platform.infrastructure.windows import process_creation

            process = win32api.OpenProcess(0x1000, False, body.pid)
            job = win32job.OpenJobObject(0x0004, False, execution["job_name"])
            try:
                if process_creation(process) != body.creation_time or not win32job.IsProcessInJob(
                    process, job
                ):
                    raise Problem("process_identity_mismatch", "维护进程身份不符", 409)
            finally:
                process.Close()
                job.Close()
            conn.execute(
                update(db.account_maintenance)
                .where(db.account_maintenance.c.id == operation_id)
                .values(status="RUNNING", execution=execution, updated_at=self.service.clock())
            )
            return {"id": operation_id, "status": "RUNNING"}

        result = self.service.mutate(
            "account-maintenance:process:" + operation_id, key, body, lambda: None, action
        )
        self.observe(operation_id)
        return result

    @staticmethod
    def _valid_platform_user_id(platform: str, value) -> bool:
        if not isinstance(value, str) or not value:
            return False
        if platform == "gdrive":
            return bool(GDRIVE_UID_PATTERN.fullmatch(value))
        return value.isascii() and value.isdecimal() and int(value) > 0 and str(int(value)) == value

    def identified(self, operation_id, key):
        operation = self.get(operation_id)
        platform = operation.get("platform", "bilibili")
        id_key = "verified_uid" if platform in ("baidu", "gdrive") else "verified_mid"
        path = Path(operation["execution"]["result_path"]).with_name("identified.json")
        try:
            if path.resolve() != path.absolute() or path.stat().st_size > 4096:
                raise ValueError()
            evidence = json.loads(path.read_text(encoding="utf-8"))
            mid = evidence[id_key]
            if (
                evidence
                != {
                    "protocol_version": 1,
                    "engine_build_id": operation["execution"]["engine_build_id"],
                    "operation_id": operation_id,
                    "type": "account_identified",
                    id_key: mid,
                }
                or type(evidence["protocol_version"]) is not int
                or not self._valid_platform_user_id(platform, mid)
            ):
                raise ValueError()
        except (OSError, ValueError, KeyError) as exc:
            raise Problem(
                "maintenance_identity_unverified", "未找到可靠的账号身份核验记录", 409
            ) from exc

        def action(conn, _):
            current = db.get(conn, db.account_maintenance, operation_id)
            if current["status"] != "RUNNING" or (
                current["expected_mid"] is not None and current["expected_mid"] != mid
            ):
                raise Problem("maintenance_fenced", "维护操作阶段或账号身份不符", 409)
            account = db.one(
                conn,
                select(db.accounts).where(
                    db.accounts.c.platform == current["platform"],
                    db.accounts.c.remote_user_id == mid,
                ),
            )
            ready = True
            if account:
                if db.one(
                    conn,
                    select(db.account_maintenance).where(
                        db.account_maintenance.c.account_id == account["id"],
                        db.account_maintenance.c.id != operation_id,
                        db.account_maintenance.c.status.in_(ACTIVE),
                    ),
                ):
                    raise Problem("maintenance_active", "同远端账号已有其他维护操作", 409)
                if current["account_id"] is None:
                    conn.execute(
                        insert(db.account_blocks).values(
                            id=uid(),
                            account_id=account["id"],
                            reason="maintenance",
                            owner=operation_id,
                            created_at=self.service.clock(),
                        )
                    )
                ready = self.waiting_reason(conn, account["id"]) is None
                conn.execute(
                    update(db.account_maintenance)
                    .where(db.account_maintenance.c.id == operation_id)
                    .values(
                        account_id=account["id"],
                        expected_mid=mid,
                        old_credential_reference=account["credential_reference"],
                    )
                )
            else:
                conn.execute(
                    update(db.account_maintenance)
                    .where(db.account_maintenance.c.id == operation_id)
                    .values(expected_mid=mid)
                )
            return {
                "id": operation_id,
                "verified_mid": mid,
                **({"verified_uid": mid} if platform in ("baidu", "gdrive") else {}),
                "ready": ready,
            }

        return self.service.mutate(
            "account-maintenance:identified:" + operation_id, key, Empty(), lambda: None, action
        )

    def _evidence(self, operation):
        platform = operation.get("platform", "bilibili")
        id_key = "verified_uid" if platform in ("baidu", "gdrive") else "verified_mid"
        path = Path(operation["execution"]["result_path"])
        if path.resolve() != path.absolute() or path.stat().st_size > 65536:
            raise ValueError("unsafe result")
        result = json.loads(path.read_text(encoding="utf-8"))
        if (
            not isinstance(result, dict)
            or type(result.get("protocol_version")) is not int
            or result["protocol_version"] != 1
            or result.get("engine_build_id") != operation["execution"]["engine_build_id"]
            or result.get("operation_id") != operation["id"]
        ):
            raise ValueError("wrong maintenance identity")
        if result.get("outcome") == "succeeded":
            mid = result.get(id_key)
            if not self._valid_platform_user_id(platform, mid):
                raise ValueError("wrong remote user id")
            reference = result.get("credential_reference")
            prefix = mid + "-"
            if (
                not isinstance(reference, str)
                or not reference.startswith(prefix)
                or not reference.endswith(".json")
            ):
                raise ValueError("invalid reference")
            if str(UUID(reference[len(prefix) : -5])) != reference[len(prefix) : -5]:
                raise ValueError("invalid reference")
            if (
                operation.get("kind") in ("login", "renew")
                and reference != f"{mid}-{operation['id']}.json"
            ):
                raise ValueError("credential version is not owned by this operation")
            if operation["expected_mid"] and mid != operation["expected_mid"]:
                raise ValueError("wrong remote user id")
            display_name = result.get("display_name")
            if not isinstance(display_name, str):
                raise ValueError("invalid display_name")
            parsed = {
                "outcome": "succeeded",
                "verified_mid": mid,
                "display_name": display_name,
                "credential_reference": reference,
            }
            vip_type = result.get("vip_type")
            if platform == "baidu" and type(vip_type) is int and vip_type >= 0:
                parsed["vip_type"] = vip_type
            root_fid = result.get("root_folder_id")
            if (
                platform == "gdrive"
                and isinstance(root_fid, str)
                and GDRIVE_REMOTE_FS_ID_PATTERN.fullmatch(root_fid)
            ):
                parsed["root_folder_id"] = root_fid
            return parsed
        code = result.get("error", {})
        code = code.get("code") if isinstance(code, dict) else None
        if (
            platform in ("baidu", "gdrive")
            and code == "CREDENTIAL_INVALID"
            and result.get("outcome") != "failed"
        ):
            raise ValueError("unconfirmed credential failure")
        allowed = {
            "QR_REQUEST_FAILED",
            "QR_UNAVAILABLE",
            "QR_EXPIRED",
            "OAUTH_CLIENT_NOT_CONFIGURED",
            "OAUTH_CLIENT_INVALID",
            "LOGIN_ACCESS_DENIED",
            "LOGIN_STATE_MISMATCH",
            "LOGIN_PLATFORM_ERROR",
            "LOGIN_NETWORK_FAILED",
            "LOGIN_PROTOCOL_ERROR",
            "LOGIN_LOCAL_TIMEOUT",
            "NETWORK_RETRYABLE",
            "RATE_LIMITED",
            "COORDINATOR_UNAVAILABLE",
            "MID_MISMATCH",
            "UID_MISMATCH",
            "IDENTITY_QUERY_FAILED",
            "CREDENTIAL_INVALID",
        }
        return {
            "outcome": "failed",
            "error": code if code in allowed else "engine_maintenance_failed",
        }

    def _validate(self, operation, mid, reference):
        """Independent read-only engine invocation. Never accepts CLI assertions as proof."""
        previous = operation["execution"].get("validation_execution")
        if previous and not previous.get("exit_confirmed"):
            proof, _ = stop_verified(previous)
            if not proof:
                raise Problem("maintenance_exit_unconfirmed", "前次凭据验证进程树尚未确认退出", 409)
        platform = operation.get("platform", "bilibili")
        try:
            engine = self.deployment(platform)
        except Problem as exc:
            if exc.code in (
                "engine_unavailable",
                "engine_incompatible",
                "oauth_client_not_configured",
                "oauth_client_invalid",
            ):
                return exc.code
            raise
        if engine.build_id != operation["execution"]["engine_build_id"]:
            raise Problem("engine_incompatible", "原维护引擎版本不可用", 409)
        identifier = uid()
        directory = self.database.config.data_dir / "maintenance" / operation["id"] / identifier
        try:
            directory.mkdir()
        except OSError as exc:
            return f"validation_prepare:{exc.errno}"
        execution = {
            "boot_id": boot_id(),
            "job_name": "Local\\UploadPlatform-Validate-" + identifier,
            "result_path": str(directory / "result.json"),
            "stderr_path": str(directory / "stderr.log"),
            "engine_build_id": engine.build_id,
        }

        def persist(value):
            with self.database.transaction() as conn:
                current = db.get(conn, db.account_maintenance, operation["id"])
                conn.execute(
                    update(db.account_maintenance)
                    .where(db.account_maintenance.c.id == operation["id"])
                    .values(execution={**current["execution"], "validation_execution": value})
                )

        persist(execution)
        subcmd = "supervised-validate" if platform in ("baidu", "gdrive") else "validate"
        try:
            host = JobHost(
                execution,
                persist,
                command=[*engine.command, subcmd],
                classify_start=True,
                isolation=self.database.config.isolation,
            )
        except ProcessNotStarted as exc:
            persist({**execution, "exit_confirmed": True, "exit_proof": "create_process_rejected"})
            if isinstance(exc, EngineImageBusy):
                return "engine_unavailable"
            return f"validation_launch:{exc.winerror or exc.errno}"
        except Problem as exc:
            if exc.code != "invalid_engine_command":
                raise
            persist({**execution, "exit_confirmed": True, "exit_proof": "invalid_engine_command"})
            return exc.code
        try:
            if platform == "baidu":
                payload = dict(
                    protocol_version=1,
                    operation_id=identifier,
                    state_root=str(engine.state_root),
                    result_path=execution["result_path"],
                    expected_uid=mid,
                    credential_reference=reference,
                )
            elif platform == "gdrive":
                payload = dict(
                    protocol_version=1,
                    operation_id=identifier,
                    state_root=str(engine.state_root),
                    result_path=execution["result_path"],
                    oauth_client_file=str(engine.oauth_client_file),
                    proxy_url=engine.proxy_url,
                    expected_uid=mid,
                    credential_reference=reference,
                )
            else:
                payload = dict(
                    protocol_version=1,
                    operation_id=identifier,
                    state_root=str(engine.state_root),
                    result_path=execution["result_path"],
                    expected_mid=mid,
                    credential_reference=reference,
                    import_file=None,
                )
            try:
                host.send(payload)
            except OSError as exc:
                if not host.stop():
                    raise Problem(
                        "maintenance_exit_unconfirmed", "凭据验证进程尚未退出", 409
                    ) from exc
            deadline = time.monotonic() + 75
            while not host.exited() and time.monotonic() < deadline:
                time.sleep(0.05)
            if host.active_count() or not host.exited():
                if not host.stop():
                    raise Problem("maintenance_exit_unconfirmed", "凭据验证进程尚未退出", 409)
            persist({**host.execution, "exit_confirmed": True})
        finally:
            host.close()
        try:
            checked = self._evidence(
                {
                    "id": identifier,
                    "platform": platform,
                    "expected_mid": mid,
                    "execution": execution,
                }
            )
            if checked["outcome"] == "succeeded" and checked["credential_reference"] == reference:
                return None
            return checked.get("error", "credential_reference_mismatch")
        except (OSError, ValueError, KeyError):
            return "maintenance_result_missing_or_invalid"

    def _finish_block(
        self, conn, account_id, operation_id, reference, verified, *, retry=False, invalid=False
    ):
        block = db.account_blocks.c
        conn.execute(
            delete(db.account_blocks).where(
                block.account_id == account_id,
                block.owner == operation_id,
                block.reason == "maintenance",
            )
        )
        target = (block.account_id == account_id, block.owner == reference)
        if invalid:
            schedule_renewal(
                conn, account_id, {"credential_reference": reference}, self.service.clock()
            )
        elif verified:
            reasons = (
                ["credential_unverified"]
                if retry
                else ["credential_unverified", "credential_invalid"]
            )
            conn.execute(delete(db.account_blocks).where(*target, block.reason.in_(reasons)))
        else:
            conn.execute(
                sqlite_insert(db.account_blocks)
                .values(
                    id=operation_id,
                    account_id=account_id,
                    owner=reference,
                    reason="credential_unverified",
                    created_at=self.service.clock(),
                )
                .on_conflict_do_update(
                    index_elements=[block.account_id, block.reason, block.owner],
                    set_={"id": operation_id},
                )
            )

    def complete(self, operation_id, key, *, supervised=None):
        with self.lock:
            completion = self.completions.setdefault(operation_id, threading.RLock())
        with completion:
            operation = self.get(operation_id)
            if operation["status"] in ("SUCCEEDED", "FAILED"):
                return 200, operation
            execution = operation["execution"]
            if not execution.get("exit_confirmed"):
                proof, reason = stop_verified(execution, timeout=0.1, terminate=False)
                if not proof:
                    raise Problem(
                        "maintenance_exit_unconfirmed",
                        "维护进程树尚未确认退出",
                        409,
                        {"reason": reason},
                    )
            # The observer may have recorded exit first. Enter VERIFYING either way,
            # and merge the latest metadata rather than overwriting a concurrent intent.
            with self.database.transaction() as conn:
                operation = db.get(conn, db.account_maintenance, operation_id)
                if operation["status"] in ("SUCCEEDED", "FAILED"):
                    return 200, operation
                execution = {**operation["execution"], "exit_confirmed": True}
                conn.execute(
                    update(db.account_maintenance)
                    .where(db.account_maintenance.c.id == operation_id)
                    .values(execution=execution, status="VERIFYING")
                )
            operation["execution"] = execution
            try:
                result = self._evidence(operation)
            except (OSError, ValueError, KeyError):
                result = {"outcome": "failed", "error": "maintenance_result_missing_or_invalid"}
            succeeded = result["outcome"] == "succeeded"
            # A cancelled login keeps the old reference and can close while its readers finish.
            if succeeded and operation["account_id"]:
                with self.database.read() as conn:
                    reason = self.waiting_reason(conn, operation["account_id"])
                if reason:
                    raise Problem("maintenance_waiting", reason, 409)
            mid = result["verified_mid"] if succeeded else operation["expected_mid"]
            reference = (
                result["credential_reference"]
                if succeeded
                else operation["old_credential_reference"]
            )
            local_check = (
                supervised is not None
                and operation["kind"] == "validate"
                and execution.get("automatic")
                and all(
                    supervised.get(k) == execution.get(k)
                    for k in ("job_name", "pid", "creation_time", "engine_build_id")
                )
                and execution.get("coordinator_pid") == os.getpid()
            )
            if local_check:
                validation_error = result.get("error")
                if succeeded and reference != operation["old_credential_reference"]:
                    validation_error = "credential_reference_mismatch"
            elif mid and reference:
                validation_error = self._validate(operation, mid, reference)
            else:
                validation_error = "credential_missing"
            verified = validation_error is None

            def action(conn, _):
                current = db.get(conn, db.account_maintenance, operation_id)
                if current["status"] in ("SUCCEEDED", "FAILED"):
                    return current
                account_id = current["account_id"]
                old_reference = current["old_credential_reference"]
                if current["generation"] != operation["generation"] or (
                    account_id
                    and old_reference
                    and db.get(conn, db.accounts, account_id)["credential_reference"]
                    != old_reference
                ):
                    raise Problem("maintenance_fenced", "维护代次或凭据已变化", 409)
                if succeeded and verified:
                    platform = current["platform"]
                    existing = db.one(
                        conn,
                        select(db.accounts).where(
                            db.accounts.c.platform == platform,
                            db.accounts.c.remote_user_id == mid,
                        ),
                    )
                    if existing and account_id is None:
                        # Repeated registration enters the existing account's maintenance domain.
                        account_id = existing["id"]
                        old_reference = existing["credential_reference"]
                        if db.one(
                            conn,
                            select(db.account_maintenance).where(
                                db.account_maintenance.c.account_id == account_id,
                                db.account_maintenance.c.status.in_(ACTIVE),
                            ),
                        ):
                            raise Problem(
                                "maintenance_active",
                                "同远端账号已有维护；保留本次凭据版本等待核验",
                                409,
                            )
                        conn.execute(
                            insert(db.account_blocks).values(
                                id=uid(),
                                account_id=account_id,
                                reason="maintenance",
                                owner=operation_id,
                                created_at=self.service.clock(),
                            )
                        )
                        if self.waiting_reason(conn, account_id):
                            conn.execute(
                                update(db.account_maintenance)
                                .where(db.account_maintenance.c.id == operation_id)
                                .values(
                                    account_id=account_id,
                                    expected_mid=mid,
                                    old_credential_reference=existing["credential_reference"],
                                    status="VERIFYING",
                                )
                            )
                            return {
                                "id": operation_id,
                                "status": "VERIFYING",
                                "account_id": account_id,
                            }
                    if account_id:
                        wait_reason = self.waiting_reason(conn, account_id)
                        if wait_reason:
                            raise Problem("maintenance_waiting", wait_reason, 409)
                        acct_row = db.get(conn, db.accounts, account_id)
                        if old_reference is None:
                            old_reference = acct_row["credential_reference"]
                        prefs = dict(acct_row.get("preferences") or {})
                        if platform == "baidu" and "vip_type" in result:
                            prefs["vip_type"] = result["vip_type"]
                        if platform == "gdrive" and "root_folder_id" in result:
                            prefs["root_folder_id"] = result["root_folder_id"]
                        conn.execute(
                            update(db.accounts)
                            .where(db.accounts.c.id == account_id)
                            .values(
                                credential_reference=reference,
                                display_name=result["display_name"],
                                preferences=prefs,
                                version=db.accounts.c.version + 1,
                            )
                        )
                    else:
                        account_id = uid()
                        if platform == "baidu":
                            prefs = {
                                "vip_type": result.get("vip_type", 0),
                                "default_remote_directory": "/",
                                "recent_remote_directories": [],
                            }
                        elif platform == "gdrive":
                            prefs = {
                                "default_remote_directory": "/",
                                "recent_remote_directories": [],
                                **(
                                    {"root_folder_id": result["root_folder_id"]}
                                    if result.get("root_folder_id")
                                    else {}
                                ),
                            }
                        else:
                            prefs = {}
                        conn.execute(
                            insert(db.accounts).values(
                                id=account_id,
                                platform=platform,
                                reference=f"{platform}:{mid}",
                                display_name=result["display_name"],
                                concurrency_limit=1 if platform in ("baidu", "gdrive") else 3,
                                remote_user_id=mid,
                                credential_reference=reference,
                                preferences=prefs,
                            )
                        )
                status = "SUCCEEDED" if succeeded and verified else "FAILED"
                meta = current["execution"]
                if account_id:
                    self._finish_block(
                        conn,
                        account_id,
                        operation_id,
                        old_reference,
                        verified,
                        retry=meta.get("reason") == "credential_retry",
                        invalid=(
                            current["platform"] in ("baidu", "gdrive")
                            and validation_error == "CREDENTIAL_INVALID"
                            and reference == old_reference
                        ),
                    )
                    if (
                        validation_error
                        in (
                            "IDENTITY_QUERY_FAILED",
                            "NETWORK_RETRYABLE",
                            "RATE_LIMITED",
                            "OAUTH_CLIENT_NOT_CONFIGURED",
                            "OAUTH_CLIENT_INVALID",
                        )
                        and reference == old_reference
                        or validation_error == "engine_unavailable"
                        and old_reference
                    ):
                        meta = self._retry_validation(meta)
                changes = dict(
                    account_id=account_id,
                    execution=meta,
                    status=status,
                    result=result,
                    credential_reference=reference if succeeded and verified else None,
                    error=None
                    if succeeded and verified
                    else validation_error or "maintenance_not_verified",
                    updated_at=self.service.clock(),
                )
                conn.execute(
                    update(db.account_maintenance)
                    .where(db.account_maintenance.c.id == operation_id)
                    .values(**changes)
                )
                return {**current, **changes}

            return self.service.mutate(
                "account-maintenance:complete:" + operation_id, key, Empty(), lambda: None, action
            )

    def enabled(self, account_id, key, body):
        def action(conn, _):
            db.get(conn, db.accounts, account_id)
            conn.execute(
                update(db.accounts)
                .where(db.accounts.c.id == account_id)
                .values(enabled=body.enabled, version=db.accounts.c.version + 1)
            )
            return db.get(conn, db.accounts, account_id)

        return self.service.mutate("account:enabled:" + account_id, key, body, lambda: None, action)

    def preferences(self, account_id, key, body: AccountPreferences):
        from upload_platform.application.contracts import normalize_cloud_remote_path

        def prepare():
            normalized_default = None
            if body.default_remote_directory is not None:
                try:
                    normalized_default = normalize_cloud_remote_path(body.default_remote_directory)
                except ValueError as exc:
                    raise Problem("invalid_path", str(exc)) from exc
            normalized_default_id = None
            if body.default_remote_directory_id is not None:
                cleaned_id = body.default_remote_directory_id.strip()
                if cleaned_id:
                    if not GDRIVE_FOLDER_ID_PATTERN.fullmatch(cleaned_id):
                        raise Problem("invalid_path", "Google Drive 默认远端目录 ID 格式非法")
                    normalized_default_id = cleaned_id
            normalized_recent = None
            if body.recent_remote_directories is not None:
                seen, deduped = set(), []
                for item in body.recent_remote_directories[:20]:
                    try:
                        p = normalize_cloud_remote_path(item)
                    except ValueError as exc:
                        raise Problem("invalid_path", str(exc)) from exc
                    if p.casefold() not in seen:
                        seen.add(p.casefold())
                        deduped.append(p)
                normalized_recent = deduped
            return normalized_default, normalized_default_id, normalized_recent

        def action(conn, prepared):
            normalized_default, normalized_default_id, normalized_recent = prepared
            account = db.get(conn, db.accounts, account_id)
            if account["platform"] not in ("baidu", "gdrive"):
                raise Problem("unsupported_operation", "远端目录偏好仅适用于网盘账号", 409)
            if (
                "default_remote_directory_id" in body.model_fields_set
                and account["platform"] != "gdrive"
            ):
                raise Problem(
                    "unsupported_operation",
                    "default_remote_directory_id 仅适用于 Google Drive 账号",
                    409,
                )
            prefs = dict(account.get("preferences") or {})
            if normalized_recent is not None:
                prefs["recent_remote_directories"] = normalized_recent[:10]
            prev_default = prefs.get("default_remote_directory", "/")
            if normalized_default is not None:
                prefs["default_remote_directory"] = normalized_default
                recents = [
                    p
                    for p in prefs.get("recent_remote_directories", [])
                    if isinstance(p, str) and p.casefold() != normalized_default.casefold()
                ]
                prefs["recent_remote_directories"] = [normalized_default, *recents][:10]
                if (
                    account["platform"] == "gdrive"
                    and "default_remote_directory_id" not in body.model_fields_set
                    and normalized_default != prev_default
                ):
                    prefs.pop("default_remote_directory_id", None)
            if (
                account["platform"] == "gdrive"
                and "default_remote_directory_id" in body.model_fields_set
            ):
                effective_dir = prefs.get("default_remote_directory", "/")
                if normalized_default_id is None:
                    prefs.pop("default_remote_directory_id", None)
                else:
                    if effective_dir == "/" and normalized_default_id != "root":
                        raise Problem(
                            "invalid_path", "默认目录为根目录 / 时，目录 ID 只能为 root 或省略"
                        )
                    if effective_dir != "/" and normalized_default_id == "root":
                        raise Problem("invalid_path", "默认目录非根目录时，目录 ID 不能为 root")
                    prefs["default_remote_directory_id"] = normalized_default_id
            conn.execute(
                update(db.accounts)
                .where(db.accounts.c.id == account_id)
                .values(preferences=prefs, version=db.accounts.c.version + 1)
            )
            return db.get(conn, db.accounts, account_id)

        return self.service.mutate("account:preferences:" + account_id, key, body, prepare, action)
