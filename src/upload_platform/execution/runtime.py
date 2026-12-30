from concurrent.futures import ThreadPoolExecutor
import logging
from pathlib import Path
import queue
import threading
import time

from pydantic import ValidationError
from sqlalchemy import select

from upload_platform.application.service import Service
from upload_platform.domain.core import Problem
from upload_platform.execution.leases import ExecutionStore
from upload_platform.execution.protocol import (
    identity,
    HostRequest,
    HostEvent,
    HostResult,
    verify_identity,
)
from upload_platform.infrastructure import database as db
from upload_platform.infrastructure.diagnostics import log_deferred_exception
from upload_platform.infrastructure.files import asset_info, write_json
from upload_platform.infrastructure.windows import (
    BadExecutableFormat,
    JobHost,
    ProcessNotStarted,
    boot_id,
    stop_verified,
)
from upload_platform.scheduling.runtime import Scheduler

logger = logging.getLogger(__name__)


def read_result(attempt, *, platform=None, owner_kind="task"):
    path = attempt["execution"].get("result_path")
    if not path or not Path(path).exists():
        return None
    try:
        recorded_adapter = attempt["execution"].get("adapter")
        if recorded_adapter and platform and recorded_adapter != platform:
            raise Problem(
                "unsupported_platform",
                f"执行记录适配器 {recorded_adapter} 与任务平台 {platform} 不一致",
                409,
            )
        adapter = recorded_adapter or platform
        if adapter == "bilibili":
            import json
            from upload_platform.adapters.bilibili.protocol import verify_result

            result_file = Path(path)
            if str(result_file.resolve()).casefold() != str(result_file.absolute()).casefold():
                raise Problem("invalid_result_path", "结果路径不得重定向", 409)
            with result_file.open("rb") as source:
                content = source.read(4 * 1024 * 1024 + 1)
            if len(content) > 4 * 1024 * 1024:
                raise Problem("invalid_result", "引擎结果超过大小限制", 409)
            return verify_result(json.loads(content), attempt).model_dump()
        if adapter == "baidu":
            from upload_platform.adapters.baidu.runtime import read_baidu_result

            return read_baidu_result(attempt, owner_kind)
        if adapter == "gdrive":
            from upload_platform.adapters.gdrive.runtime import read_gdrive_result

            return read_gdrive_result(attempt, owner_kind)
        if adapter == "fake":
            result = HostResult.model_validate_json(Path(path).read_text(encoding="utf-8"))
            verify_identity(result, attempt)
            if attempt["permission_at"] is None or result.host_sequence < attempt["host_sequence"]:
                raise Problem("invalid_result", "结果阶段或序号无效", 409)
            return result.model_dump()
        raise Problem("unsupported_platform", f"不支持读取未知适配器结果: {adapter}", 409)
    except (ValueError, ValidationError, OSError) as exc:
        raise Problem("invalid_result", "结果文件结构无效", 409) from exc


class Supervisor:
    def __init__(self, store, fault=None):
        self.store, self.config = store, store.config
        self.fault = fault or (lambda point: None)

    def current(self, original):
        with self.store.database.read() as conn:
            return db.get(conn, db.attempts, original["id"]), db.get(
                conn, db.tasks, original["task_id"]
            )

    def current_directory(self, original):
        with self.store.database.read() as conn:
            return db.get(conn, db.directory_attempts, original["id"]), db.get(
                conn, db.directory_operations, original["operation_id"]
            )

    def cancel_requested_at(self, task_id):
        with self.store.database.read() as conn:
            return conn.scalar(
                select(db.tasks.c.cancel_requested_at).where(db.tasks.c.id == task_id)
            )

    def directory_cancel_requested_at(self, operation_id):
        with self.store.database.read() as conn:
            return conn.scalar(
                select(db.directory_operations.c.cancel_requested_at).where(
                    db.directory_operations.c.id == operation_id
                )
            )

    def launch_engine(self, original, execution, command) -> JobHost | None:
        """Finish only a launch known to have failed before a child was created."""
        if execution.get("owner_kind") == "directory_operation":
            persist = self.store.process_identity_directory
            finish = self.store.finish_directory
        else:
            persist = self.store.process_identity
            finish = self.store.finish
        try:
            return JobHost(
                execution,
                lambda data: persist(original, data),
                self.fault,
                command=command,
                classify_start=True,
                isolation=self.store.config.isolation,
            )
        except BadExecutableFormat as exc:
            outcome, error, details = (
                "permanent",
                f"engine_invalid_executable_format:{exc.winerror}",
                None,
            )
        except ProcessNotStarted as exc:
            if exc.image_busy:
                owner_id = original.get("operation_id") or original.get("task_id")
                logger.warning(
                    "引擎镜像临时占用，等待自动重试: owner=%s attempt=%s winerror=%s",
                    owner_id,
                    original["id"],
                    exc.winerror,
                )
                outcome, error, details = (
                    "retryable",
                    "engine_unavailable",
                    {"winerror": exc.winerror},
                )
            else:
                outcome, error, details = (
                    "permanent",
                    f"engine_launch_failed:{exc.winerror or exc.errno}",
                    None,
                )
        except Problem as exc:
            if exc.code != "invalid_engine_command":
                raise
            outcome, error, details = "permanent", exc.code, None
        finish(
            original,
            outcome,
            proof="create_process_rejected",
            error=error,
            error_details=details,
        )
        return None

    def execute_directory(self, original):
        _, op = self.current_directory(original)
        platform = op["snapshot"]["target"]["platform"]
        from upload_platform.adapters.registry import get_platform

        spec = get_platform(platform)
        if not spec.supports_directories or platform not in ("baidu", "gdrive"):
            self.store.finish_directory(
                original,
                "permanent",
                proof="no_execution_intent",
                error="unsupported_operation",
            )
            return
        if platform == "gdrive":
            from upload_platform.adapters.gdrive.runtime import execute_directory

            execute_directory(self, original)
            return
        from upload_platform.adapters.baidu.runtime import execute_directory

        execute_directory(self, original)

    def execute(self, original):
        host = None
        try:
            attempt, task = self.current(original)
            platform = task["snapshot"]["target"]["platform"]
            from upload_platform.adapters.registry import get_platform

            get_platform(platform)
            if platform == "bilibili":
                from upload_platform.adapters.bilibili.runtime import execute

                execute(self, original)
                return
            if platform == "baidu":
                from upload_platform.adapters.baidu.runtime import execute_task

                execute_task(self, original)
                return
            if platform == "gdrive":
                from upload_platform.adapters.gdrive.runtime import execute_task

                execute_task(self, original)
                return
            if platform != "fake":
                self.store.finish(
                    original,
                    "permanent",
                    proof="no_execution_intent",
                    error="platform_execution_not_implemented",
                )
                return
            if task["cancel_requested_at"]:
                self.store.finish(original, "cancelled", proof="no_execution_intent")
                return
            try:
                for asset in task["snapshot"]["assets"]:
                    asset_info(
                        task["snapshot"]["directory"],
                        asset["relative_path"],
                        fixed_root="config_version" in task["snapshot"],
                    )
            except Problem:
                self.store.finish(
                    original, "permanent", proof="no_execution_intent", error="asset_unavailable"
                )
                return
            directory = self.config.data_dir / "executions" / original["id"]
            directory.mkdir(parents=True, exist_ok=False)
            execution = {
                "boot_id": boot_id(),
                "job_name": "Local\\UploadPlatform-" + original["execution_id"],
                "result_path": str(directory / "result.json"),
                "evidence_path": str(directory / "observation.json"),
                "stderr_path": str(directory / "stderr.log"),
                "adapter": "fake",
                "adapter_version": "1",
                "protocol_version": 1,
            }
            if not self.store.starting(original, execution):
                self.store.finish(original, "cancelled", proof="no_execution_intent")
                return
            self.fault("after_intent")
            host = JobHost(
                execution, lambda data: self.store.process_identity(original, data), self.fault
            )
            request = HostRequest(
                **identity(original),
                attempt_number=original["attempt_number"],
                options=task["snapshot"]["target"]["options"],
                result_path=execution["result_path"],
                evidence_path=execution["evidence_path"],
            )
            host.send(request.model_dump())
            started, heartbeat = time.monotonic(), time.monotonic()
            cancel_interval = min(0.5, self.config.poll_seconds * 2)
            last_cancel_check = started - cancel_interval
            granted = False
            cancelled_at = None
            error = None
            while True:
                now_mono = time.monotonic()
                elapsed = now_mono - started
                if now_mono - heartbeat >= self.config.heartbeat_seconds:
                    self.store.heartbeat(original)
                    heartbeat = time.monotonic()
                if cancelled_at is None and now_mono - last_cancel_check >= cancel_interval:
                    last_cancel_check = now_mono
                    if self.cancel_requested_at(original["task_id"]) is not None:
                        host.send({**identity(original), "type": "cancel"})
                        cancelled_at = time.monotonic()
                if (
                    (not granted and elapsed > self.config.handshake_timeout)
                    or elapsed > self.config.execution_timeout
                    or (
                        cancelled_at
                        and time.monotonic() - cancelled_at > self.config.cancel_timeout
                    )
                ):
                    error = "execution_timeout"
                    break
                try:
                    line = host.messages.get(timeout=min(self.config.poll_seconds, 0.1))
                except queue.Empty:
                    if host.exited() and host.messages.empty():
                        break
                    continue
                if line is None:
                    break
                try:
                    message = HostEvent.model_validate_json(line)
                    verify_identity(message, original)
                    accepted = self.store.host_event(original, message)
                    if accepted and message.type == "hello":
                        if self.store.permit(original):
                            self.fault("after_permission")
                            host.send({**identity(original), "type": "go"})
                            granted = True
                        else:
                            host.send({**identity(original), "type": "cancel"})
                    if message.type == "result" and message.result_path != execution["result_path"]:
                        raise Problem("invalid_result_path", "结果引用不属于当前执行", 409)
                except (ValidationError, Problem) as exc:
                    if isinstance(exc, Problem) and exc.code == "execution_fenced":
                        raise
                    error = "invalid_host_message"
                    write_json(
                        directory / "protocol-error.json",
                        {"code": error, "attempt_id": original["id"]},
                    )
                    break
            # Host may emit a valid result before exiting; wait boundedly for its entire job.
            deadline = time.monotonic() + self.config.cancel_timeout
            while time.monotonic() < deadline and not host.exited():
                if time.monotonic() - heartbeat >= self.config.heartbeat_seconds:
                    self.store.heartbeat(original)
                    heartbeat = time.monotonic()
                time.sleep(0.02)
            self.fault("before_tree_verification")
            if host.active_count() or not host.exited():
                self.store.heartbeat(original)
                exited = host.stop(self.config.cancel_timeout)
            else:
                exited = True
            if not exited:
                return  # recovery retains both occupied leases
            self.store.confirm_exit(original, "job_empty_and_host_exited")
            attempt, task = self.current(original)
            result = None
            try:
                result = read_result(attempt, platform="fake")
            except Problem:
                error = "invalid_result"
                write_json(
                    directory / "protocol-error.json", {"code": error, "attempt_id": original["id"]}
                )
            self.fault("after_result_before_commit")
            if result and error not in ("invalid_result", "invalid_host_message"):
                outcome = result["outcome"]
            elif attempt["permission_at"] is None:
                outcome = "cancelled" if task["cancel_requested_at"] else "retryable"
            else:
                outcome = "uncertain"
            if error in ("invalid_result", "invalid_host_message"):
                result = None
            self.store.finish(
                original, outcome, proof="job_empty_and_host_exited", result=result, error=error
            )
        except Exception as exc:
            # On ownership/database/launch failure, stop authorizing actions. Recovery alone
            # can conclude the old execution after acquiring its own generation.
            log_deferred_exception(
                logger,
                "supervision deferred",
                exc,
                context=f"attempt={original['id']}",
            )
        finally:
            if host:
                host.close()

    def recover(self, original):
        stop = threading.Event()

        def heartbeat():
            while not stop.wait(self.config.heartbeat_seconds):
                try:
                    self.store.heartbeat(original, recovery=True)
                except Exception:
                    stop.set()

        thread = threading.Thread(target=heartbeat, daemon=True)
        thread.start()
        try:
            saved_proof = original["execution"].get("exit_proof")
            if original["exit_confirmed"] and saved_proof in (
                "job_empty_and_host_exited",
                "previous_boot_exited",
            ):
                exited, proof = True, saved_proof
            elif not original["execution"] and original["status"] == "CREATED":
                exited, proof = True, "no_execution_intent"
            else:
                exited, proof = stop_verified(original["execution"], self.config.cancel_timeout)
            if not exited:
                self.store.recovery_note(original, proof)
                return
            if proof != "no_execution_intent":
                self.store.confirm_exit(original, proof, recovery=True)
            attempt, task = self.current(original)
            platform = task["snapshot"]["target"]["platform"]
            from upload_platform.adapters.registry import get_platform

            get_platform(platform)
            if platform == "baidu":
                from upload_platform.adapters.baidu.runtime import recover_owner

                recover_owner(self, original, "task", proof)
                return
            if platform == "gdrive":
                from upload_platform.adapters.gdrive.runtime import recover_owner

                recover_owner(self, original, "task", proof)
                return
            error, result = None, None
            if platform in ("bilibili", "fake"):
                try:
                    result = read_result(attempt, platform=platform)
                except Problem:
                    error = "invalid_result"
                authorized = (
                    attempt["handed_off_at"] if platform == "bilibili" else attempt["permission_at"]
                )
                if result:
                    outcome = result["outcome"]
                elif authorized is None:
                    outcome = "cancelled" if task["cancel_requested_at"] else "retryable"
                else:
                    outcome = "uncertain"
            else:
                error = "platform_execution_not_implemented"
                if proof == "no_execution_intent":
                    outcome = "cancelled" if task["cancel_requested_at"] else "permanent"
                else:
                    outcome = "uncertain"
            self.store.finish(
                original, outcome, proof=proof, result=result, error=error, recovery=True
            )
            if outcome == "uncertain" and platform == "bilibili":
                from upload_platform.application.remote_queries import RemoteQueries

                try:
                    RemoteQueries(Service(self.store.database)).query(
                        task["id"], original["execution_id"]
                    )
                except Problem:
                    pass  # One bounded query only; missing evidence never authorizes another upload.
        finally:
            stop.set()
            thread.join(timeout=self.config.heartbeat_seconds + 1)

    def recover_directory(self, original):
        stop = threading.Event()

        def heartbeat():
            while not stop.wait(self.config.heartbeat_seconds):
                try:
                    self.store.heartbeat_directory(original, recovery=True)
                except Exception:
                    stop.set()

        thread = threading.Thread(target=heartbeat, daemon=True)
        thread.start()
        try:
            saved_proof = original["execution"].get("exit_proof")
            if original["exit_confirmed"] and saved_proof in (
                "job_empty_and_host_exited",
                "previous_boot_exited",
            ):
                exited, proof = True, saved_proof
            elif not original["execution"] and original["status"] == "CREATED":
                exited, proof = True, "no_execution_intent"
            else:
                exited, proof = stop_verified(original["execution"], self.config.cancel_timeout)
            if not exited:
                self.store.recovery_note_directory(original, proof)
                return
            if proof != "no_execution_intent":
                self.store.confirm_exit_directory(original, proof, recovery=True)
            _, op = self.current_directory(original)
            platform = op["snapshot"]["target"]["platform"]
            from upload_platform.adapters.registry import get_platform

            spec = get_platform(platform)
            if not spec.supports_directories or platform not in ("baidu", "gdrive"):
                outcome = (
                    ("cancelled" if op["cancel_requested_at"] else "permanent")
                    if proof == "no_execution_intent"
                    else "uncertain"
                )
                self.store.finish_directory(
                    original,
                    outcome,
                    proof=proof,
                    error="unsupported_operation",
                    recovery=True,
                )
                return
            if platform == "gdrive":
                from upload_platform.adapters.gdrive.runtime import recover_owner

                recover_owner(self, original, "directory_operation", proof)
                return
            from upload_platform.adapters.baidu.runtime import recover_owner

            recover_owner(self, original, "directory_operation", proof)
        finally:
            stop.set()
            thread.join(timeout=self.config.heartbeat_seconds + 1)


class Worker:
    def __init__(self, database, *, stop=None, fault=None):
        self.database, self.config = database, database.config
        self.stop = stop or threading.Event()
        self.store = ExecutionStore(database)
        self.supervisor = Supervisor(self.store, fault)
        self.scheduler = Scheduler(
            Service(database), self.store.worker_id, self.config.lease_seconds
        )

    def run(self):
        self.database.initialize()
        self.store.register()
        from upload_platform.application.accounts import Accounts
        from upload_platform.application.remote_queries import RemoteQueries

        service = Service(self.database)
        RemoteQueries(service).recover_exited()
        accounts = Accounts(service)
        accounts.startup_validate()
        accounts.recover_observers()

        base_wait = self.config.poll_seconds
        max_schedule_wait = max(base_wait, min(1.0, base_wait * 4))
        max_idle_wait = min(self.config.heartbeat_seconds, max_schedule_wait)

        def schedule_loop():
            wait = base_wait
            while not self.stop.is_set():
                dispatched = None
                try:
                    dispatched = self.scheduler.tick()
                except Exception as exc:
                    log_deferred_exception(logger, "scheduling deferred", exc)
                if dispatched:
                    wait = base_wait
                else:
                    self.stop.wait(wait)
                    wait = min(max_schedule_wait, wait * 2)

        scheduler_thread = threading.Thread(target=schedule_loop, daemon=True)
        scheduler_thread.start()

        def maintenance_loop():
            from upload_platform.execution.collection_worker import CollectionWorker

            collections = CollectionWorker(self.database)
            with ThreadPoolExecutor(max_workers=2, thread_name_prefix="account-check") as checks:
                while not self.stop.is_set():
                    try:
                        collections.tick(stop=self.stop)
                        if not self.stop.is_set():
                            accounts.run_automatic_once(checks)
                    except Exception as exc:
                        log_deferred_exception(logger, "account maintenance deferred", exc)
                    self.stop.wait(max(self.config.poll_seconds, 1))

        maintenance_thread = threading.Thread(target=maintenance_loop, daemon=True)
        maintenance_thread.start()
        futures = set()
        idle_wait = base_wait
        try:
            with ThreadPoolExecutor(max_workers=16, thread_name_prefix="upload-supervisor") as pool:
                heartbeat = 0
                while not self.stop.is_set():
                    futures = {f for f in futures if not f.done()}
                    claimed_any = False
                    try:
                        if time.monotonic() - heartbeat >= self.config.heartbeat_seconds:
                            self.store.worker_heartbeat()
                            heartbeat = time.monotonic()
                        while not self.stop.is_set() and len(futures) < 16:
                            futures = {f for f in futures if not f.done()}
                            if len(futures) >= 16:
                                break
                            recovery = (
                                self.store.recovery_claim(prechecked=True)
                                if self.store.has_due_recovery()
                                else None
                            )
                            if recovery:
                                futures.add(pool.submit(self.supervisor.recover, recovery))
                                claimed_any = True
                                continue
                            dir_recovery = (
                                self.store.recovery_claim_directory(prechecked=True)
                                if self.store.has_due_recovery(directory=True)
                                else None
                            )
                            if dir_recovery:
                                futures.add(
                                    pool.submit(self.supervisor.recover_directory, dir_recovery)
                                )
                                claimed_any = True
                                continue
                            dir_attempt = self.store.claim_directory()
                            if dir_attempt:
                                futures.add(
                                    pool.submit(self.supervisor.execute_directory, dir_attempt)
                                )
                                claimed_any = True
                                continue
                            attempt = self.store.claim()
                            if attempt:
                                futures.add(pool.submit(self.supervisor.execute, attempt))
                                claimed_any = True
                                continue
                            break
                    except Exception as exc:
                        log_deferred_exception(logger, "worker deferred", exc)
                    if claimed_any or futures:
                        idle_wait = base_wait
                        self.stop.wait(base_wait)
                    else:
                        self.stop.wait(idle_wait)
                        idle_wait = min(max_idle_wait, idle_wait * 2)
        finally:
            self.stop.set()
            scheduler_thread.join(timeout=self.config.lease_seconds)
            maintenance_thread.join()
            self.store.worker_heartbeat("STOPPED")
