from collections import Counter
from typing import Literal

from sqlalchemy import case, func, select, tuple_
from pydantic import Field

from upload_platform.application.collections import attach
from upload_platform.application.contracts import CollectionSummary, StrictModel
from upload_platform.application.login_sessions import public_block_reasons
from upload_platform.domain.core import DEFINITE, Problem, timestamp, aggregate
from upload_platform.infrastructure import database as db


class TaskRow(StrictModel):
    collection: CollectionSummary | None = None
    id: str
    work_id: str
    unit_id: str
    target_id: str
    ledger_id: str
    account_id: str
    previous_task_id: str | None
    parent_directory_operation_id: str | None = None
    submission_round: int
    status: str
    version: int
    snapshot: dict = Field(
        description="任务冻结快照；列表、概览与批次成员响应默认省略重复的 manifest，单条任务详情接口完整返回"
    )
    execution_type: str
    scheduled_at: float
    max_lateness_seconds: int
    retry_policy: dict
    attempt_count: int
    next_attempt_at: float
    current_attempt_id: str | None
    fence: int
    cancel_requested_at: float | None
    created_at: float = Field(description="Unix time in seconds")
    updated_at: float
    completed_at: float | None


class TaskAction(StrictModel):
    allowed: bool
    reason: str | None
    confirmation_sequence: int | None = None


class TaskDetail(TaskRow):
    attempt: dict | None
    receipt: dict | None
    evidence_ref: str | None = None
    available_actions: dict[str, TaskAction]


class TaskPage(StrictModel):
    items: list[TaskRow]
    next_cursor: str | None


class DirectoryOperationRow(StrictModel):
    id: str
    work_id: str
    unit_id: str
    target_id: str
    ledger_id: str
    account_id: str
    parent_operation_id: str | None = None
    previous_operation_id: str | None = None
    submission_round: int
    logical_id: str
    remote_path: str
    status: str
    result_source: str | None = None
    remote_fs_id: str | None = None
    blocked_reason: str | None = None
    evidence: dict | None = None
    last_observation: dict | None = None
    version: int
    snapshot: dict = Field(
        description="目录操作冻结快照；批次成员响应默认省略重复的 manifest，单条目录操作详情接口完整返回"
    )
    execution_type: str
    scheduled_at: float
    max_lateness_seconds: int
    retry_policy: dict
    attempt_count: int
    next_attempt_at: float
    current_attempt_id: str | None = None
    fence: int
    cancel_requested_at: float | None = None
    created_at: float = Field(description="Unix time in seconds")
    updated_at: float
    completed_at: float | None = None


class DirectoryOperationDetail(DirectoryOperationRow):
    attempt: dict | None = None
    engine_operation: dict | None = None
    available_actions: dict[str, TaskAction]


class DirectoryOperationCancelResponse(StrictModel):
    directory_operation_id: str
    status: str
    message: str


class DirectoryOperationResubmitResponse(StrictModel):
    work_id: str
    batch_id: str
    directory_operation_id: str
    previous_operation_id: str
    submission_round: int
    status: str
    engine_operation_id: str


class DirectoryResolutionResponse(StrictModel):
    resolution_id: str
    directory_operation_id: str
    status: str


class AccountView(StrictModel):
    id: str
    platform: str
    reference: str
    display_name: str
    concurrency_limit: int
    remote_user_id: str | None = None
    credential_reference: str | None = None
    enabled: bool
    version: int
    preferences: dict


class RemoteDirectoryItem(StrictModel):
    fs_id: int | str
    path: str
    server_filename: str = ""
    size: int = 0
    isdir: int = 0
    category: int = 0
    md5: str | None = None
    server_ctime: int = 0
    server_mtime: int = 0
    writable: bool | None = None


class RemoteDirectoryListing(StrictModel):
    dir: str
    parent_id: str | None = None
    items: list[RemoteDirectoryItem]
    next_page_token: str | None = None


class RemoteQueryRow(StrictModel):
    id: str
    account_id: str
    task_id: str | None = None
    directory_operation_id: str | None = None
    status: str
    generation: int
    execution: dict | None = None
    result: dict | None = None
    error: str | None = None
    started_at: float
    ended_at: float | None = None


class RemoteQueryList(StrictModel):
    items: list[RemoteQueryRow]


class EventRow(StrictModel):
    id: str
    sequence: int
    aggregate_id: str
    task_id: str | None = None
    attempt_id: str | None = None
    directory_operation_id: str | None = None
    directory_attempt_id: str | None = None
    type: str
    payload: dict
    created_at: float


class EventPage(StrictModel):
    items: list[EventRow]
    next_sequence: int
    earliest_sequence: int | None = None
    has_more: bool


class DirectoryEventPage(EventPage):
    pass


class BatchMemberRow(StrictModel):
    id: str
    batch_id: str
    member_kind: Literal["task", "directory_operation"]
    task_id: str | None = None
    directory_operation_id: str | None = None
    ownership: Literal["owned", "referenced_terminal"]
    position: int


class BatchDetail(StrictModel):
    id: str
    work_id: str
    root_id: str
    config_version: str | None = None
    manifest_snapshot: dict
    source: dict | None = None
    kind: Literal["file_set", "mixed"]
    execution_type: Literal["immediate", "scheduled"]
    created_at: float
    status: str
    counts: dict[str, int]
    members: list[BatchMemberRow]
    tasks: list[TaskRow]
    directory_operations: list[DirectoryOperationRow]


class BatchCancelResponse(StrictModel):
    batch_id: str
    cancelled_task_ids: list[str]
    cancelled_directory_operation_ids: list[str]


class BatchSummary(StrictModel):
    id: str
    work_id: str
    title: str | None = None
    kind: str
    execution_type: str
    created_at: float
    status: str
    counts: dict[str, int]
    task_count: int
    directory_count: int


class BatchPage(StrictModel):
    items: list[BatchSummary]
    next_cursor: str | None = None


# 面板与健康检查只展示在线或近 24 小时内有过心跳的 Worker，避免长期重启后历史行无限拉长。
WORKER_RECENT_WINDOW_SECONDS = 24 * 3600


class Dashboard:
    def __init__(self, service, login):
        self.service = service
        self.database = service.database
        self.config = self.database.config
        self.login = login

    def platforms(self, *, accounts_rows=None, block_ids=None):
        from upload_platform.adapters.registry import (
            list_platform_descriptors,
            probe_engine_capabilities,
        )

        prefetched = probe_engine_capabilities(self.config)
        login = self.login.capabilities(prefetched=prefetched)
        if accounts_rows is None or block_ids is None:
            with self.database.read() as conn:
                accounts_rows = db.many(
                    conn, select(db.accounts.c.id, db.accounts.c.platform, db.accounts.c.enabled)
                )
                block_ids = set(conn.execute(select(db.account_blocks.c.account_id)).scalars())

        available = {}
        for account in accounts_rows:
            if account["enabled"] and account["id"] not in block_ids:
                available[account["platform"]] = available.get(account["platform"], 0) + 1

        return list_platform_descriptors(self.config, login, available, prefetched_caps=prefetched)

    def workers(self, conn):
        at = self.service.clock()
        active_cutoff = at - self.config.lease_seconds
        recent_cutoff = at - WORKER_RECENT_WINDOW_SECONDS
        w = db.workers.c
        rows = db.many(
            conn,
            select(db.workers)
            .where(
                ((w.status == "RUNNING") & (w.heartbeat_at > active_cutoff))
                | (w.heartbeat_at >= recent_cutoff)
            )
            .order_by(w.heartbeat_at.desc(), w.id.desc()),
        )
        return [
            {
                **worker,
                "active": worker["status"] == "RUNNING" and worker["heartbeat_at"] > active_cutoff,
            }
            for worker in rows
        ]

    @staticmethod
    def _waiting_accounts(conn, counts):
        if not counts:
            return []
        account, block = db.accounts.c, db.account_blocks.c
        waiting = {}
        rows = conn.execute(
            select(
                account.id, account.platform, account.display_name, account.enabled, block.reason
            )
            .select_from(db.accounts.outerjoin(db.account_blocks))
            .where(
                account.id.in_(counts.keys()),
                account.enabled.is_(False) | block.id.is_not(None),
            )
            .order_by(account.id)
        )
        for row in rows:
            if row.id not in waiting:
                waiting[row.id] = dict(
                    id=row.id,
                    platform=row.platform,
                    display_name=row.display_name,
                    count=counts[row.id],
                    enabled=row.enabled,
                    block_reasons=[],
                )
            if row.reason:
                waiting[row.id]["block_reasons"].append(row.reason)
        for item in waiting.values():
            item["block_reasons"] = public_block_reasons(item["block_reasons"])
        return list(waiting.values())

    def batch_progress(self, batch_id):
        batch, member = db.submission_batches.c, db.batch_members.c
        task, directory = db.tasks.c, db.directory_operations.c
        at = self.service.clock()

        def due_account(item):
            due = (
                (member.ownership == "owned")
                & item.status.in_(("QUEUED", "RETRY_WAIT"))
                & (item.scheduled_at <= at)
                & (item.next_attempt_at <= at)
                & item.cancel_requested_at.is_(None)
            )
            return case((due, item.account_id)).label("due_account")

        with self.database.read() as conn:
            header = db.one(
                conn,
                select(batch.id, batch.work_id, batch.kind, batch.created_at).where(
                    batch.id == batch_id
                ),
            )
            if header is None:
                raise Problem("not_found", "批次不存在", 404)
            tasks = db.many(
                conn,
                select(
                    task.id,
                    task.status,
                    task.created_at,
                    member.ownership,
                    due_account(task),
                    task.snapshot["remote_path"].as_string().label("remote_path"),
                    task.snapshot["metadata"]["title"].as_string().label("title"),
                    task.snapshot["blocked_reason"].as_string().label("blocked_reason"),
                )
                .select_from(db.batch_members.join(db.tasks, member.task_id == task.id))
                .where(member.batch_id == batch_id)
                .order_by(member.position),
            )
            directories = db.many(
                conn,
                select(
                    directory.id,
                    directory.version,
                    directory.status,
                    directory.remote_path,
                    directory.blocked_reason,
                    directory.remote_fs_id,
                    directory.result_source,
                    directory.last_observation,
                    directory.cancel_requested_at,
                    member.ownership,
                    due_account(directory),
                )
                .select_from(
                    db.batch_members.join(
                        db.directory_operations, member.directory_operation_id == directory.id
                    )
                )
                .where(member.batch_id == batch_id)
                .order_by(member.position),
            )
            members = tasks + directories
            counts = Counter(row.pop("due_account") for row in members)
            counts.pop(None, None)
            waiting = self._waiting_accounts(conn, counts)
        return {
            **header,
            **aggregate([row["status"] for row in members]),
            "tasks": tasks,
            "directory_operations": directories,
            "waiting_accounts": waiting,
        }

    def overview(self, version):
        with self.database.read() as conn:
            counts = dict(
                conn.execute(
                    select(db.tasks.c.status, func.count()).group_by(db.tasks.c.status)
                ).all()
            )
            account_rows = db.many(
                conn, select(db.accounts.c.id, db.accounts.c.platform, db.accounts.c.enabled)
            )
            block_ids = set(conn.execute(select(db.account_blocks.c.account_id)).scalars())
            recent = db.many(conn, select(db.tasks).order_by(db.tasks.c.created_at.desc()).limit(8))
            attach(conn, recent)
            incidents = db.many(
                conn,
                select(db.tasks)
                .with_hint(db.tasks, "INDEXED BY tasks_incidents_updated", "sqlite")
                .where(db.INCIDENT_TASKS_PREDICATE)
                .order_by(db.tasks.c.updated_at.desc())
                .limit(5),
            )
            workers = self.workers(conn)
            self.service.strip_manifests(recent + incidents)
        return {
            "version": version,
            "api": "ready",
            "database": "ready",
            "data_directory": str(self.config.data_dir),
            "workers": workers,
            "worker_active": any(worker["active"] for worker in workers),
            "accounts": len(account_rows),
            "task_counts": counts,
            "terminal_tasks": sum(counts.get(state, 0) for state in DEFINITE),
            "recent_tasks": recent,
            "incidents": incidents,
            "platforms": self.platforms(accounts_rows=account_rows, block_ids=block_ids),
        }

    def tasks(self, limit, cursor, order, work_id, status, account_id, platform, since, until):
        start = timestamp(since) if since is not None else None
        stop = timestamp(until) if until is not None else None
        if start is not None and stop is not None and start > stop:
            raise Problem("invalid_time", "起始时间须早于结束时间")
        tasks, targets = db.tasks.c, db.targets.c
        query = select(db.tasks)
        if platform is not None:
            query = query.join(db.targets, targets.id == tasks.target_id).where(
                targets.platform == platform
            )
        for column, value in (
            (tasks.work_id, work_id),
            (tasks.status, status),
            (tasks.account_id, account_id),
        ):
            if value is not None:
                query = query.where(column == value)
        if start is not None:
            query = query.where(tasks.created_at >= start)
        if stop is not None:
            query = query.where(tasks.created_at <= stop)
        with self.database.read() as conn:
            if order is None:
                if cursor:
                    query = query.where(tasks.id > cursor)
                query = query.order_by(tasks.id)
            else:
                newest = order == "newest"
                if cursor:
                    pivot = db.one(conn, select(db.tasks).where(tasks.id == cursor))
                    if pivot is None:
                        raise Problem("invalid_cursor", "任务列表游标无效")
                    position = tuple_(tasks.created_at, tasks.id)
                    value = (pivot["created_at"], pivot["id"])
                    query = query.where(position < value if newest else position > value)
                query = query.order_by(
                    *(
                        column.desc() if newest else column.asc()
                        for column in (tasks.created_at, tasks.id)
                    )
                )
            rows = db.many(conn, query.limit(limit + 1))
            attach(conn, rows)
            self.service.strip_manifests(rows[:limit])
        return {
            "items": rows[:limit],
            "next_cursor": rows[limit - 1]["id"] if len(rows) > limit else None,
        }
