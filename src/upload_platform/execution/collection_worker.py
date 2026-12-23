"""Post-acceptance collection work. This path never invokes the upload command."""

import json
import logging
import time

from sqlalchemy import delete, insert, select, update

from upload_platform.domain.core import Problem, now, uid
from upload_platform.infrastructure import database as db
from upload_platform.infrastructure.diagnostics import (
    format_exception_summary,
    format_sanitized_traceback,
)
from upload_platform.infrastructure.windows import EngineImageBusy, JobHost

logger = logging.getLogger(__name__)

JOBS = db.collection_jobs
CREATES = db.collection_creations


class RemoteError(Exception):
    def __init__(self, reason, *, rejected=False, retry_read=False):
        super().__init__(reason)
        self.rejected = rejected
        self.retry_read = retry_read


class EngineCollection:
    def __init__(self, database, account, task):
        self.config = database.config
        self.engine = self.config.bilibili
        self.account = account
        self.target = task["snapshot"]["target"]

    def __call__(self, action, job, *, before_send=None):
        self.config.require_engine("bilibili")
        if (
            self.engine.build_id != self.target["engine_build_id"]
            or self.account["remote_user_id"] != self.target["expected_mid"]
        ):
            raise RemoteError("投稿账号或引擎构建已改变")
        operation = uid()
        directory = self.config.data_dir / "collections" / operation
        directory.mkdir(parents=True)
        request = dict(
            protocol_version=1,
            operation_id=operation,
            action=action,
            expected_mid=self.target["expected_mid"],
            credential_reference=self.account["credential_reference"],
            state_root=str(self.engine.state_root),
            name=job["name"],
            aid=job["aid"],
            season_id=job["season_id"],
        )
        execution = dict(
            job_name="Local\\UploadPlatform-Collection-" + operation,
            stderr_path=str(directory / "stderr.log"),
            engine_build_id=self.engine.build_id,
        )
        host = JobHost(
            execution,
            lambda _: None,
            command=[*self.engine.command, "collection"],
            kill_on_close=True,
            isolation=self.config.isolation,
        )
        try:
            if before_send is not None:
                before_send()
            host.send(request)
            end = time.monotonic() + 100
            while not host.exited() or host.active_count():
                if time.monotonic() > end:
                    raise RemoteError("B 站归集请求超时，需核对远端结果")
                time.sleep(0.05)
            host.reader.join(2)
            line = host.messages.get_nowait()
            reply = json.loads(line or "")
            if (
                host.protocol_overflow
                or reply.get("protocol_version") != 1
                or reply.get("operation_id") != operation
                or reply.get("engine_build_id") != self.engine.build_id
                or reply.get("mid") != request["expected_mid"]
            ):
                raise RemoteError("引擎结果与本次归集请求不符")
            code = reply.get("error")
            if code:
                messages = {
                    "COLLECTION_REJECTED": "B 站拒绝该操作，请检查合集权限、可见性或审核状态",
                    "COLLECTION_NOT_VISIBLE": "当前账号暂时查不到选定的合集",
                    "CREDENTIAL_INVALID": "B 站账号凭据失效",
                    "COVER_FAILED": "合集封面准备失败",
                }
                reason = messages.get(code, "B 站未能确认本次归集操作")
                rejection = reply.get("rejection") or {}
                stage = {
                    "list": "查询合集",
                    "cover": "上传合集封面",
                    "create": "创建合集",
                    "members": "查询成员",
                    "add": "加入合集",
                }.get(rejection.get("stage"))
                if stage and type(rejection.get("code")) is int:
                    reason = f"B 站在{stage}时返回 {rejection['code']}"
                    explanation = rejection.get("reason")
                    if (
                        isinstance(explanation, str)
                        and explanation
                        and len(explanation) <= 80
                        and all(
                            "\u3400" <= ch <= "\u9fff" or ch in " ，。！？、：；（）"
                            for ch in explanation
                        )
                    ):
                        reason += "：" + explanation
                raise RemoteError(
                    reason,
                    retry_read=code == "COLLECTION_NOT_VISIBLE",
                    rejected=code
                    in (
                        "COLLECTION_REJECTED",
                        "COVER_FAILED",
                        "CREDENTIAL_INVALID",
                        "ARCHIVE_IDENTITY_MISMATCH",
                    ),
                )
            if not isinstance(reply.get("result"), dict):
                raise RemoteError("引擎未返回归集结果")
            return reply["result"]
        finally:
            if not host.exited() or host.active_count():
                host.stop()
            host.close()


class CollectionWorker:
    def __init__(self, database, remote=EngineCollection):
        self.database, self.remote = database, remote

    def tick(self, *, stop=None):
        import win32event
        import win32api

        engine = self.database.config.bilibili
        if not engine or self.database.config.engine_reason("bilibili"):
            return
        with self.database.read() as conn:
            candidates = db.many(
                conn,
                select(JOBS)
                .where(
                    JOBS.c.state.in_(["pending", "uncertain"]),
                    JOBS.c.aid.is_not(None),
                    JOBS.c.due <= now(),
                )
                .order_by(JOBS.c.due, JOBS.c.id),
            )
        for job in candidates:
            if stop is not None and stop.is_set():
                return
            # Kernel ownership is released even if the Worker is terminated. The short-lived
            # engine process is separately confined to a kill-on-close Job Object.
            mutex = win32event.CreateMutex(
                None, False, "Local\\UploadPlatform-CollectionAccount-" + job["account_id"]
            )
            try:
                if win32event.WaitForSingleObject(mutex, 0) not in (0, 0x80):
                    continue
                try:
                    if self.handle(job):
                        return
                finally:
                    win32event.ReleaseMutex(mutex)
            finally:
                win32api.CloseHandle(mutex)

    def handle(self, candidate):
        token = uid()
        with self.database.transaction() as conn:
            job = db.get(conn, JOBS, candidate["id"])
            account = db.get(conn, db.accounts, job["account_id"])
            # Acquiring the account mutex proves an old owner of this account has exited.
            conn.execute(
                update(JOBS)
                .where(JOBS.c.account_id == account["id"], JOBS.c.owner.is_not(None))
                .values(owner=None)
            )
            if job["state"] not in ("pending", "uncertain") or job["due"] > now() or not job["aid"]:
                return False
            if (
                not account["enabled"]
                or db.one(
                    conn,
                    select(db.account_blocks.c.id).where(
                        db.account_blocks.c.account_id == account["id"]
                    ),
                )
                or db.one(
                    conn,
                    select(db.leases.c.id).where(
                        db.leases.c.scope == "account:" + account["id"],
                        db.leases.c.released_at.is_(None),
                    ),
                )
            ):
                return False
            task = db.get(conn, db.tasks, job["task_id"])
            conn.execute(update(JOBS).where(JOBS.c.id == job["id"]).values(owner=token))
        remote = self.remote(self.database, account, task)
        try:
            self.process(job, token, remote)
        except EngineImageBusy:
            pass  # No request was sent. Keep the previous state, including any add_sent evidence.
        except RemoteError as exc:
            if exc.retry_read:
                self.save(job, token, state="uncertain", due=now() + 60, error=str(exc))
            else:
                self.save(job, token, state="failed", error=str(exc))
        except Exception as exc:
            if isinstance(exc, Problem) and exc.code in (
                "engine_unavailable",
                "engine_incompatible",
                "collection_fenced",
            ):
                return True
            logger.warning(
                "归集任务执行异常: job_id=%s task_id=%s detail=%s\n%s",
                job["id"],
                job["task_id"],
                format_exception_summary(exc, max_chars=300),
                format_sanitized_traceback(exc),
            )
            self.save(
                job,
                token,
                state="uncertain",
                due=now() + 60,
                error="归集操作中断，等待核对远端结果",
            )
        finally:
            with self.database.transaction() as conn:
                conn.execute(
                    update(JOBS)
                    .where(JOBS.c.id == job["id"], JOBS.c.owner == token)
                    .values(owner=None)
                )
        return True

    def save(self, job, token, **values):
        if values.get("state") in ("joined", "failed", "uncertain"):
            values["owner"] = None
        with self.database.transaction() as conn:
            changed = conn.execute(
                update(JOBS).where(JOBS.c.id == job["id"], JOBS.c.owner == token).values(**values)
            )
            if not changed.rowcount:
                raise Problem("collection_fenced", "归集执行资格已改变", 409)
            db.add_event(
                conn,
                job["task_id"],
                "collection.updated",
                {
                    k: v
                    for k, v in values.items()
                    if k in ("state", "season_id", "error", "add_sent")
                },
                task_id=job["task_id"],
                at=now(),
            )
        job.update(values)

    def select_season(self, job, token, remote):
        key = (CREATES.c.account_id == job["account_id"], CREATES.c.name == job["name"])
        with self.database.read() as conn:
            record = db.one(conn, select(CREATES).where(*key))
        found = remote("find", {**job, "season_id": record["season_id"] if record else None})
        count = found.get("count")
        first = found.get("first")
        if (
            type(count) is not int
            or count < 0
            or (count and (type(first) is not int or first <= 0))
            or (not count and first is not None)
        ):
            raise RemoteError("合集列表不完整")
        known_name = found.get("known_name")
        if not count and record and record["season_id"] and known_name == job["name"]:
            self.save(job, token, season_id=record["season_id"], match_count=count, error=None)
            return True
        if count and record:
            with self.database.transaction() as conn:
                conn.execute(update(CREATES).where(*key).values(season_id=first))
        elif (
            not count
            and record
            and record["season_id"]
            and isinstance(known_name, str)
            and known_name.strip()
        ):
            # The old ID is still visible under a different name.
            with self.database.transaction() as conn:
                conn.execute(delete(CREATES).where(*key))
            record = None
        if not count and record:
            self.save(
                job,
                token,
                state="uncertain",
                due=now() + 60,
                error="已有同名创建记录，等待 B 站列表可核对",
            )
            return False
        if not count:

            def reserve():
                with self.database.transaction() as conn:
                    if db.get(conn, JOBS, job["id"])["owner"] != token:
                        raise Problem("collection_fenced", "归集执行资格已改变", 409)
                    conn.execute(
                        insert(CREATES).values(
                            id=uid(), account_id=job["account_id"], name=job["name"]
                        )
                    )

            try:
                first = remote("create", job, before_send=reserve).get("season_id")
            except RemoteError as exc:
                if exc.rejected:
                    with self.database.transaction() as conn:
                        conn.execute(delete(CREATES).where(*key, CREATES.c.season_id.is_(None)))
                    raise
                self.save(job, token, state="uncertain", due=now() + 60, error=str(exc))
                return False
            if type(first) is not int or first <= 0:
                self.save(
                    job,
                    token,
                    state="uncertain",
                    due=now() + 60,
                    error="创建合集的返回编号无效，需核对",
                )
                return False
            with self.database.transaction() as conn:
                conn.execute(update(CREATES).where(*key).values(season_id=first))
                conn.execute(
                    update(JOBS)
                    .where(JOBS.c.id == job["id"], JOBS.c.owner == token)
                    .values(season_id=first, match_count=count)
                )
        self.save(job, token, season_id=first, match_count=count, state="pending", error=None)
        return True

    def process(self, job, token, remote):
        if not job["season_id"] and not self.select_season(job, token, remote):
            return
        observed = remote("inspect", job).get("joined")
        if type(observed) is not bool:
            raise RemoteError("合集成员信息不完整")
        if not observed and not job["add_sent"]:
            try:
                remote("add", job, before_send=lambda: self.save(job, token, add_sent=True))
            except RemoteError as exc:
                if exc.rejected:
                    self.save(job, token, add_sent=False)
                    raise
                self.save(job, token, state="uncertain", due=now() + 60, error=str(exc))
                return
            observed = remote("inspect", job).get("joined")
        if observed is True:
            self.save(job, token, state="joined", error=None, due=now())
        else:
            self.save(
                job,
                token,
                state="uncertain",
                due=now() + 60,
                error="加稿请求可能已发出，等待合集成员确认",
            )
