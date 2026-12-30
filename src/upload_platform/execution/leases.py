from dataclasses import dataclass
import os

from sqlalchemy import Float, bindparam, case, delete, exists, insert, select, tuple_, update

from upload_platform.application.service import directory_state, task_state
from upload_platform.domain.core import Problem, uid, now, transition, ACTIVE_ATTEMPTS
from upload_platform.infrastructure import database as db
from upload_platform.infrastructure.windows import boot_id


@dataclass(frozen=True)
class _OwnerTarget:
    """区分任务与目录操作在 9 对机械对称租约方法中的表、列、事件前缀与提示文案。"""

    owner_kind: str
    owner_table: object
    attempt_table: object
    owner_fk: str
    lease_fk: object
    state_fn: object
    attempt_event_prefix: str
    engine_event_prefix: str
    recovery_event_prefix: str
    event_owner_kwarg: str
    event_attempt_kwarg: str
    finalize_intent_phases: tuple[str, ...]
    clear_intent_phases: tuple[str, ...]
    fenced_message: str
    accepted_error: str
    permit_error: str
    event_type_error: str
    event_perm_error: str
    exit_proof_error: str

    def add_event(self, conn, owner_id, attempt_id, kind, payload=None, *, at):
        db.add_event(
            conn,
            owner_id,
            kind,
            payload,
            **{
                self.event_owner_kwarg: owner_id,
                self.event_attempt_kwarg: attempt_id,
            },
            at=at,
        )


_TASK_TARGET = _OwnerTarget(
    owner_kind="task",
    owner_table=db.tasks,
    attempt_table=db.attempts,
    owner_fk="task_id",
    lease_fk=db.leases.c.attempt_id,
    state_fn=task_state,
    attempt_event_prefix="attempt",
    engine_event_prefix="engine",
    recovery_event_prefix="recovery",
    event_owner_kwarg="task_id",
    event_attempt_kwarg="attempt_id",
    finalize_intent_phases=("precreate_intent", "create_intent"),
    clear_intent_phases=("uploading_chunks", "finished"),
    fenced_message="执行所有权已失效，禁止提交或授权新动作",
    accepted_error="百度引擎受理阶段无效",
    permit_error="百度引擎未完成受理或已授予许可",
    event_type_error="百度任务阶段消息类型无效",
    event_perm_error="百度任务未获执行许可不能报告执行进度",
    exit_proof_error="缺少可靠执行树退出证据",
)
_DIR_TARGET = _OwnerTarget(
    owner_kind="directory_operation",
    owner_table=db.directory_operations,
    attempt_table=db.directory_attempts,
    owner_fk="operation_id",
    lease_fk=db.leases.c.directory_attempt_id,
    state_fn=directory_state,
    attempt_event_prefix="directory_attempt",
    engine_event_prefix="directory_engine",
    recovery_event_prefix="directory_recovery",
    event_owner_kwarg="directory_operation_id",
    event_attempt_kwarg="directory_attempt_id",
    finalize_intent_phases=("mkdir_intent",),
    clear_intent_phases=("finished",),
    fenced_message="目录执行所有权已失效，禁止提交或授权新动作",
    accepted_error="百度目录操作受理阶段无效",
    permit_error="百度目录操作未完成受理或已授予许可",
    event_type_error="百度目录操作阶段消息类型无效",
    event_perm_error="百度目录操作未获许可不能报告执行进度",
    exit_proof_error="缺少可靠目录执行树退出证据",
)


_CLAIM_PAGE_SIZE = 64
# Worker 注册后顺手清理 7 天以上且无历史执行尝试引用的旧心跳记录（有界分批，不新增后台线程）。
WORKER_STALE_PRUNE_SECONDS = 7 * 86400
_WORKER_PRUNE_BATCH_LIMIT = 50
# 高频重复分片进度阶段：observed_events 只保留当前阶段最新一条，events 表按阶段首尾与里程碑节流。
_BAIDU_REPETITIVE_PHASES = frozenset({"hashing", "uploading_chunks"})
_BILIBILI_REPETITIVE_PHASES = frozenset({"uploading"})
_PROGRESS_EVENT_MIN_PCT_STEP = 5.0
_PROGRESS_EVENT_MIN_SECONDS = 10.0


def _chunk_progress(details: dict | None) -> tuple[int, int] | None:
    if not isinstance(details, dict):
        return None
    completed = details.get("completed_chunks")
    total = details.get("total_chunks")
    if type(completed) is int and type(total) is int and total > 0:
        return completed, total
    return None


def _compact_observed_events(
    observed: dict,
    *,
    prev_phase: str,
    prev_sequence: int,
    phase: str,
    sequence: int,
    value: dict,
    repetitive_phases: frozenset[str],
) -> dict:
    updated = dict(observed)
    if phase in repetitive_phases and prev_phase == phase:
        updated.pop(str(prev_sequence), None)
    updated[str(sequence)] = value
    return updated


def _should_emit_progress_event(
    execution: dict,
    *,
    prev_phase: str,
    phase: str,
    details: dict | None,
    at: float,
    repetitive_phases: frozenset[str],
) -> tuple[bool, dict | None]:
    if phase not in repetitive_phases:
        return True, None
    chunk = _chunk_progress(details)
    pct = (chunk[0] * 100.0) / chunk[1] if chunk is not None else None
    final_chunk = chunk is not None and chunk[0] >= chunk[1]
    mark = execution.get("progress_event_mark")
    emit = (
        prev_phase != phase
        or final_chunk
        or not isinstance(mark, dict)
        or mark.get("phase") != phase
        or (
            pct is not None
            and isinstance(mark.get("pct"), (int, float))
            and pct - mark["pct"] >= _PROGRESS_EVENT_MIN_PCT_STEP
        )
        or (
            isinstance(mark.get("at"), (int, float))
            and at - mark["at"] >= _PROGRESS_EVENT_MIN_SECONDS
        )
    )
    if not emit:
        return False, None
    return True, {"phase": phase, "at": at, "pct": pct}


def _record_observed_progress(
    attempt: dict,
    *,
    sequence: int,
    phase: str,
    value: dict,
    details: dict | None,
    at: float,
    repetitive_phases: frozenset[str],
) -> tuple[bool, dict | None, bool]:
    """校验阶段消息序号、折叠高频 observed_events 并计算是否需要写入 events 表。"""
    observed = attempt["execution"].get("observed_events", {})
    key = str(sequence)
    if key in observed:
        if observed[key] != value:
            raise Problem("host_sequence", "同序号事件内容冲突", 409)
        return True, None, False
    if sequence <= attempt["host_sequence"]:
        raise Problem("host_sequence", "阶段事件序号倒退", 409)
    next_observed = _compact_observed_events(
        observed,
        prev_phase=attempt["phase"],
        prev_sequence=attempt["host_sequence"],
        phase=phase,
        sequence=sequence,
        value=value,
        repetitive_phases=repetitive_phases,
    )
    emit_event, next_mark = _should_emit_progress_event(
        attempt["execution"],
        prev_phase=attempt["phase"],
        phase=phase,
        details=details,
        at=at,
        repetitive_phases=repetitive_phases,
    )
    next_execution = {**attempt["execution"], "observed_events": next_observed}
    if next_mark is not None:
        next_execution["progress_event_mark"] = next_mark
    elif phase not in repetitive_phases:
        next_execution.pop("progress_event_mark", None)
    return False, next_execution, emit_event


def _candidate_query(table, due_predicate, index_name):
    """只复用查询结构。每次领取重新传入时刻，在当前事务中判断账号名额。"""
    c = table.c
    at = bindparam("claim_at", type_=Float)
    expired = (
        (c.status == "QUEUED")
        & (c.attempt_count == 0)
        & (c.execution_type == "scheduled")
        & (at - c.scheduled_at > c.max_lateness_seconds)
    )
    settle_as = case(
        (c.cancel_requested_at.is_not(None), "CANCELLED"),
        (expired, "EXPIRED"),
    )
    order = (c.next_attempt_at, c.created_at, c.id)
    return (
        select(
            *order,
            c.status,
            c.version,
            c.current_attempt_id,
            c.account_id,
            c.attempt_count,
            settle_as.label("settle_as"),
            c.retry_policy["max_attempts"].as_integer().label("max_attempts"),
        )
        .with_hint(table, f"INDEXED BY {index_name}", "sqlite")
        .where(
            due_predicate,
            c.next_attempt_at <= at,
            c.scheduled_at <= at,
        )
        .order_by(*order)
        .limit(_CLAIM_PAGE_SIZE)
    )


_TASK_CANDIDATES = _candidate_query(db.tasks, db.DUE_TASKS_PREDICATE, "tasks_claim_due")
_DIRECTORY_CANDIDATES = _candidate_query(
    db.directory_operations, db.DUE_DIRS_PREDICATE, "dir_ops_claim_due"
)


class ExecutionStore:
    def __init__(self, database, worker_id=None, clock=now):
        self.database, self.config, self.clock = database, database.config, clock
        self.worker_id = worker_id or uid()

    def register(self):
        boot = boot_id()
        with self.database.transaction() as conn:
            at = self.clock()
            conn.execute(
                insert(db.workers).values(
                    id=self.worker_id,
                    boot_id=boot,
                    pid=os.getpid(),
                    heartbeat_at=at,
                    status="RUNNING",
                )
            )
        # 在注册写锁外只读筛选可清理旧行，仅确有候选时才开启小批短写事务并原子复核外键引用。
        stale_cutoff = at - max(WORKER_STALE_PRUNE_SECONDS, self.config.lease_seconds)
        with self.database.read() as conn:
            stale_ids = list(
                conn.scalars(
                    select(db.workers.c.id).where(
                        db.workers.c.id != self.worker_id,
                        db.workers.c.heartbeat_at < stale_cutoff,
                    )
                )
            )
            if not stale_ids:
                return
            referenced = set()
            for part in db.chunks(stale_ids):
                referenced.update(
                    conn.scalars(
                        select(db.attempts.c.worker_id)
                        .where(db.attempts.c.worker_id.in_(part))
                        .distinct()
                    )
                )
                referenced.update(
                    conn.scalars(
                        select(db.directory_attempts.c.worker_id)
                        .where(db.directory_attempts.c.worker_id.in_(part))
                        .distinct()
                    )
                )
        prunable = [wid for wid in stale_ids if wid not in referenced][:_WORKER_PRUNE_BATCH_LIMIT]
        if not prunable:
            return
        with self.database.transaction() as conn:
            conn.execute(
                delete(db.workers).where(
                    db.workers.c.id.in_(prunable),
                    db.workers.c.heartbeat_at < stale_cutoff,
                    ~exists(select(1).where(db.attempts.c.worker_id == db.workers.c.id)),
                    ~exists(select(1).where(db.directory_attempts.c.worker_id == db.workers.c.id)),
                )
            )

    def worker_heartbeat(self, status="RUNNING"):
        with self.database.transaction() as conn:
            conn.execute(
                update(db.workers)
                .where(db.workers.c.id == self.worker_id)
                .values(heartbeat_at=self.clock(), status=status)
            )

    def bump(self, conn, scope, slot):
        counter = db.one(
            conn,
            select(db.counters).where(db.counters.c.scope == scope, db.counters.c.slot == slot),
        )
        if counter:
            generation = counter["generation"] + 1
            conn.execute(
                update(db.counters)
                .where(db.counters.c.id == counter["id"])
                .values(generation=generation)
            )
        else:
            generation = 1
            conn.execute(
                insert(db.counters).values(id=uid(), scope=scope, slot=slot, generation=generation)
            )
        return generation

    def _claim_candidates(self, conn, query, at):
        """按队列顺序返回需要收尾的项或有可用名额的项。"""
        slots = {}
        paused = self.config.isolation and self.config.isolation.paused()
        if paused:
            c = query.selected_columns
            blocked = select(db.accounts.c.id).where(db.accounts.c.platform.in_(paused))
            query = query.where(c.account_id.not_in(blocked) | c.settle_as.is_not(None))
        page = query
        while True:
            rows = conn.execute(page, {"claim_at": at}).mappings().all()
            for item in rows:
                if item["settle_as"] is not None:
                    yield item, None
                    continue
                if item["attempt_count"] >= item["max_attempts"]:
                    continue
                account_id = item["account_id"]
                if account_id not in slots:
                    slots[account_id] = self.available_account_slot(conn, account_id)
                slot = slots[account_id]
                if slot is not None:
                    yield item, slot
            if len(rows) < _CLAIM_PAGE_SIZE:
                return
            last = rows[-1]
            c = query.selected_columns
            page = query.where(
                tuple_(c.next_attempt_at, c.created_at, c.id)
                > (last["next_attempt_at"], last["created_at"], last["id"])
            )
            # 无名额只影响新领取，续页仍须按顺序处理取消和过期。
            unavailable = [key for key, slot in slots.items() if slot is None]
            if unavailable:
                page = page.where(c.account_id.not_in(unavailable) | c.settle_as.is_not(None))

    @staticmethod
    def available_account_slot(conn, account_id):
        account = db.get(conn, db.accounts, account_id)
        if not account["enabled"]:
            return None
        if conn.scalar(
            select(db.collection_jobs.c.id)
            .where(
                db.collection_jobs.c.account_id == account_id,
                db.collection_jobs.c.owner.is_not(None),
            )
            .limit(1)
        ) or conn.scalar(
            select(db.account_blocks.c.id)
            .where(db.account_blocks.c.account_id == account_id)
            .limit(1)
        ):
            return None
        occupied = set(
            conn.scalars(
                select(db.leases.c.slot).where(
                    db.leases.c.scope == "account:" + account_id, db.leases.c.released_at.is_(None)
                )
            )
        )
        return next(
            (slot for slot in range(account["concurrency_limit"]) if slot not in occupied), None
        )

    def _has_due_queue_item(self, table, due_predicate, index_name):
        """先经轻量只读探查确认存在到期候选，空队列时避免争抢 SQLite 全局写锁。
        此处不预读账号与租约表，确保锁边界复查与受阻账号读取次数约定不变。
        """
        c = table.c
        at = self.clock()
        with self.database.read() as conn:
            return (
                conn.scalar(
                    select(c.id)
                    .with_hint(table, f"INDEXED BY {index_name}", "sqlite")
                    .where(
                        due_predicate,
                        c.next_attempt_at <= at,
                        c.scheduled_at <= at,
                    )
                    .limit(1)
                )
                is not None
            )

    def _has_active_attempt(self, table, predicate):
        """经活跃尝试局部索引只读确认是否存在未结束尝试；不预判租期过期以保留锁后时钟边界。"""
        with self.database.read() as conn:
            return conn.scalar(select(table.c.id).where(predicate).limit(1)) is not None

    def has_due_recovery(self, *, directory=False):
        """供 Worker 主循环在进入恢复写事务前只读判断是否真有已过期尝试。"""
        table = db.directory_attempts if directory else db.attempts
        predicate = db.ACTIVE_DIR_ATTEMPTS_PREDICATE if directory else db.ACTIVE_ATTEMPTS_PREDICATE
        lease_fk = db.leases.c.directory_attempt_id if directory else db.leases.c.attempt_id
        at = self.clock()
        with self.database.read() as conn:
            active = db.many(
                conn,
                select(
                    table.c.id,
                    table.c.recovery_owner,
                    table.c.recovery_expires,
                    table.c.error,
                    table.c.exit_confirmed,
                    table.c.execution,
                ).where(predicate),
            )
            lease_check_ids = []
            for attempt in active:
                if self._inspection_paused(attempt):
                    continue
                if attempt["recovery_owner"]:
                    if attempt["recovery_expires"] <= at:
                        return True
                else:
                    lease_check_ids.append(attempt["id"])
            if not lease_check_ids:
                return False
            for part in db.chunks(lease_check_ids):
                if (
                    conn.scalar(
                        select(db.leases.c.id)
                        .where(
                            lease_fk.is_not(None),
                            lease_fk.in_(part),
                            db.leases.c.released_at.is_(None),
                            db.leases.c.expires_at <= at,
                        )
                        .limit(1)
                    )
                    is not None
                ):
                    return True
        return False

    def claim(self):
        if not self._has_due_queue_item(db.tasks, db.DUE_TASKS_PREDICATE, "tasks_claim_due"):
            return None
        with self.database.transaction() as conn:
            at = self.clock()
            for task, slot in self._claim_candidates(conn, _TASK_CANDIDATES, at):
                if task["settle_as"] is not None:
                    task_state(conn, task, task["settle_as"], at)
                    continue
                account_id = task["account_id"]
                account_scope, task_scope = "account:" + account_id, "task:" + task["id"]
                if db.one(
                    conn,
                    select(db.leases).where(
                        db.leases.c.scope == task_scope, db.leases.c.released_at.is_(None)
                    ),
                ):
                    continue
                fence, account_fence = (
                    self.bump(conn, task_scope, 0),
                    self.bump(conn, account_scope, slot),
                )
                attempt = dict(
                    id=uid(),
                    task_id=task["id"],
                    attempt_number=task["attempt_count"] + 1,
                    worker_id=self.worker_id,
                    status="CREATED",
                    phase="claimed",
                    execution_id=uid(),
                    fence=fence,
                    execution={},
                    permission_at=None,
                    handed_off_at=None,
                    exit_confirmed=False,
                    host_sequence=0,
                    result=None,
                    error=None,
                    recovery_owner=None,
                    recovery_generation=0,
                    recovery_expires=None,
                    started_at=at,
                    heartbeat_at=at,
                    ended_at=None,
                )
                conn.execute(insert(db.attempts).values(**attempt))
                for scope, index, generation in [
                    (task_scope, 0, fence),
                    (account_scope, slot, account_fence),
                ]:
                    conn.execute(
                        insert(db.leases).values(
                            scope=scope,
                            slot=index,
                            attempt_id=attempt["id"],
                            generation=generation,
                            expires_at=at + self.config.lease_seconds,
                        )
                    )
                task_state(
                    conn,
                    task,
                    "CLAIMED",
                    at,
                    attempt_count=attempt["attempt_number"],
                    current_attempt_id=attempt["id"],
                    fence=fence,
                )
                return attempt
        return None

    def _owned(self, target: _OwnerTarget, conn, original, recovery=False):
        at = self.clock()
        attempt = db.get(conn, target.attempt_table, original["id"])
        owner = db.get(conn, target.owner_table, attempt[target.owner_fk])
        valid = (
            attempt["status"] in ACTIVE_ATTEMPTS
            and owner["current_attempt_id"] == attempt["id"]
            and owner["fence"] == original["fence"]
        )
        if recovery:
            valid = (
                valid
                and attempt["recovery_owner"] == self.worker_id
                and attempt["recovery_generation"] == original["recovery_generation"]
                and attempt["recovery_expires"] > at
            )
        else:
            leases = db.many(
                conn,
                select(db.leases).where(
                    target.lease_fk == attempt["id"], db.leases.c.released_at.is_(None)
                ),
            )
            valid = (
                valid
                and attempt["worker_id"] == self.worker_id
                and attempt["recovery_owner"] is None
                and len(leases) == 2
                and all(lease["expires_at"] > at for lease in leases)
            )
        if not valid:
            raise Problem("execution_fenced", target.fenced_message, 409)
        return owner, attempt

    def _heartbeat(self, target: _OwnerTarget, attempt, recovery=False):
        with self.database.transaction() as conn:
            at = self.clock()
            self._owned(target, conn, attempt, recovery)
            if recovery:
                conn.execute(
                    update(target.attempt_table)
                    .where(target.attempt_table.c.id == attempt["id"])
                    .values(recovery_expires=at + self.config.lease_seconds)
                )
            else:
                conn.execute(
                    update(db.leases)
                    .where(target.lease_fk == attempt["id"], db.leases.c.released_at.is_(None))
                    .values(expires_at=at + self.config.lease_seconds)
                )
                conn.execute(
                    update(target.attempt_table)
                    .where(target.attempt_table.c.id == attempt["id"])
                    .values(heartbeat_at=at)
                )

    def _starting(self, target: _OwnerTarget, original, execution):
        with self.database.transaction() as conn:
            owner, attempt = self._owned(target, conn, original)
            if owner["cancel_requested_at"]:
                return False
            target.state_fn(conn, owner, "VALIDATING", self.clock())
            transition(attempt["status"], "STARTING", attempt=True)
            conn.execute(
                update(target.attempt_table)
                .where(target.attempt_table.c.id == attempt["id"])
                .values(status="STARTING", phase="execution_intent", execution=execution)
            )
            target.add_event(
                conn,
                owner["id"],
                attempt["id"],
                f"{target.attempt_event_prefix}.starting",
                at=self.clock(),
            )
            return True

    def _process_identity(self, target: _OwnerTarget, original, execution):
        with self.database.transaction() as conn:
            self._owned(target, conn, original)
            conn.execute(
                update(target.attempt_table)
                .where(target.attempt_table.c.id == original["id"])
                .values(execution=execution, phase="process_recorded")
            )
        if execution.get("adapter") in ("baidu", "gdrive"):
            from upload_platform.execution.job_observer import retain_job

            retain_job(self.database, original["id"])

    @staticmethod
    def _verify_cloud_message_identity(message, owner_kind: str, attempt: dict, operation_id: str):
        if attempt["execution"].get("adapter") == "gdrive":
            from upload_platform.adapters.gdrive.protocol import verify_identity

            verify_identity(message, owner_kind, attempt, operation_id)
        else:
            from upload_platform.adapters.baidu.protocol import verify_identity

            verify_identity(message, owner_kind, attempt, operation_id)

    def _baidu_accepted(self, target: _OwnerTarget, original, message):
        with self.database.transaction() as conn:
            owner, attempt = self._owned(target, conn, original)
            operation_id = attempt["execution"]["operation_id"]
            self._verify_cloud_message_identity(message, target.owner_kind, attempt, operation_id)
            if (
                message.type != "progress"
                or message.phase != "accepted"
                or message.sequence != 1
                or attempt["status"] != "STARTING"
                or attempt["execution"].get("accepted")
                or attempt["permission_at"] is not None
            ):
                raise Problem("invalid_handshake", target.accepted_error, 409)
            at = self.clock()
            observed = dict(attempt["execution"].get("observed_events", {}))
            observed[str(message.sequence)] = message.model_dump()
            conn.execute(
                update(target.attempt_table)
                .where(target.attempt_table.c.id == attempt["id"])
                .values(
                    host_sequence=message.sequence,
                    phase="accepted",
                    execution={
                        **attempt["execution"],
                        "accepted": True,
                        "observed_events": observed,
                    },
                )
            )
            conn.execute(
                update(db.engine_operations)
                .where(db.engine_operations.c.id == operation_id)
                .values(accepted_at=at, updated_at=at)
            )
            target.add_event(
                conn,
                owner["id"],
                attempt["id"],
                f"{target.engine_event_prefix}.accepted",
                {"sequence": message.sequence, "details": message.details or {}},
                at=at,
            )

    def _baidu_permit(self, target: _OwnerTarget, original):
        with self.database.transaction() as conn:
            owner, attempt = self._owned(target, conn, original)
            if owner["cancel_requested_at"] is not None:
                return False
            if not attempt["execution"].get("accepted") or attempt["permission_at"] is not None:
                raise Problem("invalid_handshake", target.permit_error, 409)
            at = self.clock()
            target.state_fn(conn, owner, "RUNNING", at)
            transition(attempt["status"], "RUNNING", attempt=True)
            conn.execute(
                update(target.attempt_table)
                .where(target.attempt_table.c.id == attempt["id"])
                .values(status="RUNNING", phase="permitted", permission_at=at)
            )
            target.add_event(
                conn,
                owner["id"],
                attempt["id"],
                f"{target.attempt_event_prefix}.permitted",
                {"operation_id": attempt["execution"]["operation_id"]},
                at=at,
            )
            return True

    def _baidu_event(self, target: _OwnerTarget, original, message):
        with self.database.transaction() as conn:
            owner, attempt = self._owned(target, conn, original)
            operation_id = attempt["execution"]["operation_id"]
            self._verify_cloud_message_identity(message, target.owner_kind, attempt, operation_id)
            if message.type != "progress" or message.phase == "accepted":
                raise Problem("host_phase", target.event_type_error, 409)
            if attempt["permission_at"] is None and message.phase != "finished":
                raise Problem("host_phase", target.event_perm_error, 409)
            at = self.clock()
            replayed, next_execution, emit_event = _record_observed_progress(
                attempt,
                sequence=message.sequence,
                phase=message.phase,
                value=message.model_dump(),
                details=message.details,
                at=at,
                repetitive_phases=_BAIDU_REPETITIVE_PHASES,
            )
            if replayed:
                return
            conn.execute(
                update(target.attempt_table)
                .where(target.attempt_table.c.id == attempt["id"])
                .values(
                    host_sequence=message.sequence,
                    phase=message.phase,
                    execution=next_execution,
                )
            )
            eo_updates = {"updated_at": at}
            if message.phase in target.finalize_intent_phases:
                eo_updates["finalize_intent"] = message.phase
            elif message.phase in target.clear_intent_phases:
                eo_updates["finalize_intent"] = None
            conn.execute(
                update(db.engine_operations)
                .where(db.engine_operations.c.id == operation_id)
                .values(**eo_updates)
            )
            if emit_event:
                target.add_event(
                    conn,
                    owner["id"],
                    attempt["id"],
                    f"{target.engine_event_prefix}.progress",
                    {
                        "sequence": message.sequence,
                        "phase": message.phase,
                        "details": message.details or {},
                    },
                    at=at,
                )

    def _recovery_note(self, target: _OwnerTarget, original, reason):
        with self.database.transaction() as conn:
            owner, attempt = self._owned(target, conn, original, True)
            self._delay_stalled_recovery(conn, target.attempt_table, attempt, reason)
            if attempt["error"] != reason:
                conn.execute(
                    update(target.attempt_table)
                    .where(target.attempt_table.c.id == attempt["id"])
                    .values(error=reason)
                )
                target.add_event(
                    conn,
                    owner["id"],
                    attempt["id"],
                    f"{target.recovery_event_prefix}.blocked",
                    {"reason": reason},
                    at=self.clock(),
                )

    def _confirm_exit(self, target: _OwnerTarget, original, proof, *, recovery=False):
        """在关闭活动 Job 句柄前持久化已核实的进程树退出证明，同时保持两条租约名额不释放。"""
        if proof not in ("job_empty_and_host_exited", "previous_boot_exited"):
            raise Problem("exit_unconfirmed", target.exit_proof_error, 409)
        with self.database.transaction() as conn:
            owner, attempt = self._owned(target, conn, original, recovery)
            if attempt["exit_confirmed"]:
                return
            conn.execute(
                update(target.attempt_table)
                .where(target.attempt_table.c.id == attempt["id"])
                .values(
                    exit_confirmed=True,
                    execution={**attempt["execution"], "exit_proof": proof},
                )
            )
            target.add_event(
                conn,
                owner["id"],
                attempt["id"],
                f"{target.attempt_event_prefix}.exit_confirmed",
                {"proof": proof},
                at=self.clock(),
            )

    def owned(self, conn, original, recovery=False):
        return self._owned(_TASK_TARGET, conn, original, recovery)

    def heartbeat(self, attempt, recovery=False):
        self._heartbeat(_TASK_TARGET, attempt, recovery)

    def starting(self, original, execution):
        return self._starting(_TASK_TARGET, original, execution)

    def process_identity(self, original, execution):
        self._process_identity(_TASK_TARGET, original, execution)

    def permit(self, original):
        with self.database.transaction() as conn:
            task, attempt = self.owned(conn, original)
            if task["cancel_requested_at"]:
                return False
            if attempt["host_sequence"] != 1 or attempt["permission_at"] is not None:
                raise Problem("invalid_handshake", "未收到有效首次握手", 409)
            task_state(conn, task, "RUNNING", self.clock())
            transition(attempt["status"], "RUNNING", attempt=True)
            conn.execute(
                update(db.attempts)
                .where(db.attempts.c.id == attempt["id"])
                .values(status="RUNNING", phase="permission_saved", permission_at=self.clock())
            )
            return True

    def host_event(self, original, message):
        with self.database.transaction() as conn:
            task, attempt = self.owned(conn, original)
            if message.host_sequence <= attempt["host_sequence"]:
                return False
            if message.host_sequence != attempt["host_sequence"] + 1:
                raise Problem("host_sequence", "宿主事件序号不连续", 409)
            if (
                message.type == "hello"
                and (message.host_sequence != 1 or attempt["permission_at"] is not None)
            ) or (message.type != "hello" and attempt["permission_at"] is None):
                raise Problem("host_phase", "宿主消息阶段无效", 409)
            conn.execute(
                update(db.attempts)
                .where(db.attempts.c.id == attempt["id"])
                .values(host_sequence=message.host_sequence, phase=message.phase or message.type)
            )
            db.add_event(
                conn,
                task["id"],
                "host." + message.type,
                message.model_dump(exclude_none=True),
                task_id=task["id"],
                attempt_id=attempt["id"],
                at=self.clock(),
            )
            return True

    def bilibili_hello(self, original, message):
        from upload_platform.adapters.bilibili.protocol import verify_identity

        with self.database.transaction() as conn:
            _, attempt = self.owned(conn, original)
            verify_identity(message, attempt)
            if message.type != "hello" or attempt["handed_off_at"] is not None:
                raise Problem("invalid_handshake", "引擎握手阶段无效", 409)
            conn.execute(
                update(db.attempts)
                .where(db.attempts.c.id == attempt["id"])
                .values(execution={**attempt["execution"], "hello_received": True})
            )

    def handoff(self, original):
        with self.database.transaction() as conn:
            task, attempt = self.owned(conn, original)
            if task["cancel_requested_at"] is not None:
                return False
            if (
                not attempt["execution"].get("hello_received")
                or attempt["handed_off_at"] is not None
            ):
                raise Problem("invalid_handshake", "引擎未完成握手或任务已经交接", 409)
            at = self.clock()
            task_state(conn, task, "RUNNING", at)
            transition(attempt["status"], "RUNNING", attempt=True)
            conn.execute(
                update(db.attempts)
                .where(db.attempts.c.id == attempt["id"])
                .values(status="RUNNING", phase="handed_off", handed_off_at=at)
            )
            db.add_event(
                conn,
                task["id"],
                "attempt.handed_off",
                task_id=task["id"],
                attempt_id=attempt["id"],
                at=at,
            )
            return True

    def bilibili_event(self, original, message):
        from upload_platform.adapters.bilibili.protocol import verify_identity

        with self.database.transaction() as conn:
            task, attempt = self.owned(conn, original)
            verify_identity(message, attempt)
            if attempt["handed_off_at"] is None or message.type != "progress":
                raise Problem("host_phase", "未交接执行不能报告进度", 409)
            at = self.clock()
            replayed, next_execution, emit_event = _record_observed_progress(
                attempt,
                sequence=message.sequence,
                phase=message.phase,
                value=message.model_dump(),
                details=message.details,
                at=at,
                repetitive_phases=_BILIBILI_REPETITIVE_PHASES,
            )
            if replayed:
                return
            conn.execute(
                update(db.attempts)
                .where(db.attempts.c.id == attempt["id"])
                .values(
                    host_sequence=message.sequence,
                    phase=message.phase,
                    execution=next_execution,
                )
            )
            if emit_event:
                db.add_event(
                    conn,
                    task["id"],
                    "engine.progress",
                    {"sequence": message.sequence, "phase": message.phase},
                    task_id=task["id"],
                    attempt_id=attempt["id"],
                    at=at,
                )

    def baidu_accepted(self, original, message):
        self._baidu_accepted(_TASK_TARGET, original, message)

    def baidu_permit(self, original):
        return self._baidu_permit(_TASK_TARGET, original)

    def baidu_event(self, original, message):
        self._baidu_event(_TASK_TARGET, original, message)

    def await_baidu_inspection(
        self, original, *, directory, recovery=False, reason="baidu_inspect_pending"
    ):
        owned = self.owned_directory if directory else self.owned
        change_state = directory_state if directory else task_state
        table = db.directory_attempts if directory else db.attempts
        with self.database.transaction() as conn:
            owner, attempt = owned(conn, original, recovery)
            if not attempt["exit_confirmed"] or attempt["execution"].get("adapter") not in (
                "baidu",
                "gdrive",
            ):
                raise Problem("exit_unconfirmed", "尚无网盘执行树退出证明", 409)
            if owner["status"] != "RECOVERY_PENDING":
                change_state(conn, owner, "RECOVERY_PENDING", self.clock())
            values = {}
            if attempt["error"] != reason:
                values["error"] = reason
            if reason in ("baidu_inspect_timeout", "gdrive_inspect_timeout"):
                count = attempt["execution"].get("inspect_timeout_count", 0)
                if type(count) is not int or count < 0:
                    count = 0
                values["execution"] = {
                    **attempt["execution"],
                    "inspect_timeout_count": count + 1,
                }
            if values:
                conn.execute(update(table).where(table.c.id == attempt["id"]).values(**values))

    def _inspection_paused(self, attempt):
        adapter = attempt["execution"].get("adapter")
        return (
            attempt["error"] in ("baidu_inspect_pending", "gdrive_inspect_pending")
            and attempt["exit_confirmed"]
            and adapter in ("baidu", "gdrive")
            and self.config.engine_reason(adapter) == "engine_unavailable"
        )

    def recovery_claim(self, *, prechecked=False):
        if not prechecked and not self._has_active_attempt(
            db.attempts, db.ACTIVE_ATTEMPTS_PREDICATE
        ):
            return None
        with self.database.transaction() as conn:
            at = self.clock()
            candidates = db.many(
                conn,
                select(db.attempts)
                .where(db.ACTIVE_ATTEMPTS_PREDICATE)
                .order_by(db.attempts.c.started_at),
            )
            for attempt in candidates:
                if self._inspection_paused(attempt):
                    continue
                if attempt["recovery_owner"]:
                    if attempt["recovery_expires"] > at:
                        continue
                else:
                    expired = db.one(
                        conn,
                        select(db.leases).where(
                            db.leases.c.attempt_id == attempt["id"],
                            db.leases.c.released_at.is_(None),
                            db.leases.c.expires_at <= at,
                        ),
                    )
                    if not expired:
                        continue
                task = db.get(conn, db.tasks, attempt["task_id"])
                if task["status"] != "RECOVERY_PENDING":
                    task_state(conn, task, "RECOVERY_PENDING", at)
                values = {
                    "recovery_owner": self.worker_id,
                    "recovery_generation": attempt["recovery_generation"] + 1,
                    "recovery_expires": at + self.config.lease_seconds,
                }
                conn.execute(
                    update(db.attempts).where(db.attempts.c.id == attempt["id"]).values(**values)
                )
                db.add_event(
                    conn,
                    task["id"],
                    "recovery.claimed",
                    {"generation": values["recovery_generation"]},
                    task_id=task["id"],
                    attempt_id=attempt["id"],
                    at=at,
                )
                return {**attempt, **values}
        return None

    def recovery_note(self, original, reason):
        self._recovery_note(_TASK_TARGET, original, reason)

    def _delay_stalled_recovery(self, conn, table, attempt, reason):
        if (
            attempt["execution"].get("adapter") in ("baidu", "gdrive")
            and reason == attempt["error"]
            and not attempt["exit_confirmed"]
        ):
            delay = self.config.lease_seconds * 2 ** min(attempt["recovery_generation"] - 1, 3)
            conn.execute(
                update(table)
                .where(table.c.id == attempt["id"])
                .values(recovery_expires=self.clock() + delay)
            )

    def confirm_exit(self, original, proof, *, recovery=False):
        self._confirm_exit(_TASK_TARGET, original, proof, recovery=recovery)

    @staticmethod
    def _validate_create_process_rejected(
        *, recovery, attempt, authorized, outcome, result, error, message
    ):
        allowed_outcome = outcome == "permanent" or (
            outcome == "retryable" and error == "engine_unavailable"
        )
        if (
            recovery
            or attempt["phase"] != "execution_intent"
            or authorized is not None
            or attempt["execution"].get("pid") is not None
            or not allowed_outcome
            or result is not None
        ):
            raise Problem("unsafe_outcome", message, 409)

    def _retry_wait_next_at(self, owner, at, *, proof, error):
        configured = owner["retry_policy"]["retry_delays_seconds"][owner["attempt_count"] - 1]
        if proof == "create_process_rejected" and error == "engine_unavailable":
            if self.config.isolation is not None:
                return at
            return at + max(configured, 5)
        return at + configured

    def finish(
        self,
        original,
        outcome,
        *,
        proof,
        result=None,
        recovered_receipt=None,
        error=None,
        error_details=None,
        recovery=False,
        probe_retryable_verified=False,
    ):
        if not proof:
            raise Problem("exit_unconfirmed", "没有执行树退出证据，不能释放名额", 409)
        with self.database.transaction() as conn:
            from upload_platform.adapters.registry import get_platform

            at = self.clock()
            task, attempt = self.owned(conn, original, recovery)
            platform = task["snapshot"]["target"]["platform"]
            get_platform(platform)
            bilibili = platform == "bilibili"
            baidu = platform == "baidu"
            gdrive = platform == "gdrive"
            cloud = baidu or gdrive
            fake = platform == "fake"
            if not (bilibili or cloud or fake):
                raise Problem("unsupported_platform", f"不支持平台 {platform} 的执行收尾", 409)
            authorized = attempt["handed_off_at"] if bilibili else attempt["permission_at"]
            evidence = {}
            if bilibili:
                if proof == "create_process_rejected":
                    self._validate_create_process_rejected(
                        recovery=recovery,
                        attempt=attempt,
                        authorized=authorized,
                        outcome=outcome,
                        result=result,
                        error=error,
                        message="进程未创建的证据与当前尝试不符",
                    )
                    evidence["execution"] = {**attempt["execution"], "exit_proof": proof}
                    if task["cancel_requested_at"] is not None:
                        outcome = "cancelled"
                elif attempt["execution"] and not attempt["exit_confirmed"]:
                    raise Problem("exit_unconfirmed", "必须独立确认引擎进程树退出", 409)
                if authorized is not None and (
                    outcome == "cancelled"
                    or (result is None and outcome in ("retryable", "permanent", "succeeded"))
                ):
                    raise Problem("unsafe_outcome", "已交接执行缺少安全收尾证据", 409)
            elif cloud:
                if gdrive:
                    from upload_platform.adapters.gdrive.runtime import (
                        _has_uncleared_finalize_intent,
                    )
                else:
                    from upload_platform.adapters.baidu.runtime import (
                        _has_uncleared_finalize_intent,
                    )

                if proof == "create_process_rejected":
                    self._validate_create_process_rejected(
                        recovery=recovery,
                        attempt=attempt,
                        authorized=authorized,
                        outcome=outcome,
                        result=result,
                        error=error,
                        message="进程未创建的证据与当前尝试不符",
                    )
                    evidence["execution"] = {**attempt["execution"], "exit_proof": proof}
                    if task["cancel_requested_at"] is not None:
                        outcome = "cancelled"
                elif attempt["execution"] and not attempt["exit_confirmed"]:
                    raise Problem("exit_unconfirmed", "必须独立确认网盘引擎进程树退出", 409)
                if authorized is not None and result is None:
                    if outcome == "permanent":
                        raise Problem(
                            "unsafe_outcome", "已获许可的网盘执行缺少永久失败结果证据", 409
                        )
                    allow_308_retry = (
                        gdrive
                        and outcome == "retryable"
                        and probe_retryable_verified
                        and task["cancel_requested_at"] is None
                    )
                    if (
                        outcome in ("cancelled", "retryable")
                        and not allow_308_retry
                        and _has_uncleared_finalize_intent(attempt)
                    ):
                        raise Problem(
                            "unsafe_outcome",
                            "网盘执行已观测到未决成品意图，缺少结果前禁止取消或重试",
                            409,
                        )
            if result is not None:
                if bilibili:
                    from upload_platform.adapters.bilibili.protocol import verify_result

                    parsed = verify_result(result, attempt)
                elif cloud:
                    if gdrive:
                        from upload_platform.adapters.gdrive.protocol import verify_result
                    else:
                        from upload_platform.adapters.baidu.protocol import verify_result

                    op_id = attempt["execution"].get("operation_id")
                    if not op_id:
                        raise Problem(
                            "platform_execution_not_implemented",
                            "网盘执行记录缺少 operation_id，拒绝伪造结果",
                            409,
                        )
                    parsed = verify_result(result, "task", attempt, op_id)
                elif fake:
                    from upload_platform.execution.protocol import HostResult, verify_identity

                    parsed = HostResult.model_validate(result)
                    verify_identity(parsed, attempt)
                    if authorized is None or parsed.host_sequence < attempt["host_sequence"]:
                        raise Problem("invalid_result", "结果缺少有效许可或已过时", 409)
                else:
                    raise Problem("unsupported_platform", f"不支持平台 {platform} 的结果校验", 409)
                if parsed.outcome != outcome:
                    raise Problem("invalid_result", "结果不能被改写为其他结论", 409)
            if (bilibili or cloud) and (
                (result and (result.get("error") or {}).get("code") == "CREDENTIAL_INVALID")
                or error == "CREDENTIAL_INVALID"
            ):
                from upload_platform.application.accounts import schedule_renewal

                schedule_renewal(conn, task["account_id"], attempt["execution"], at)
            if outcome == "succeeded":
                if authorized is None:
                    raise Problem("invalid_success", "成功缺少执行许可证据", 409)
                if result is not None:
                    receipt_evidence = result["receipt"]
                elif cloud and isinstance(recovered_receipt, dict):
                    if gdrive:
                        from upload_platform.adapters.gdrive.protocol import (
                            validate_gdrive_receipt as validate_cloud_receipt,
                        )
                    else:
                        from upload_platform.adapters.baidu.protocol import (
                            validate_baidu_receipt as validate_cloud_receipt,
                        )

                    op_id = attempt["execution"].get("operation_id")
                    expected_uid = attempt["execution"].get("expected_uid")
                    try:
                        validate_cloud_receipt(
                            recovered_receipt,
                            owner_kind="task",
                            operation_id=op_id,
                            expected_uid=expected_uid,
                            remote_path=attempt["execution"].get("remote_path"),
                        )
                    except ValueError as exc:
                        raise Problem("invalid_success", "恢复的网盘成功回执证据无效", 409) from exc
                    receipt_evidence = recovered_receipt
                else:
                    raise Problem("invalid_success", "成功缺少许可与结果证据", 409)
                state, attempt_state = "SUCCEEDED", "SUCCEEDED"
                conn.execute(
                    insert(db.receipts).values(
                        id=uid(),
                        task_id=task["id"],
                        attempt_id=attempt["id"],
                        source="adapter",
                        fake=fake,
                        evidence=receipt_evidence,
                        review_status=receipt_evidence.get("review_status") if bilibili else None,
                        last_query_at=receipt_evidence.get("queried_at") if bilibili else None,
                    )
                )
                if bilibili:
                    from upload_platform.application.collections import register_receipt

                    register_receipt(conn, task, receipt_evidence)
            elif outcome == "retryable":
                state = (
                    "RETRY_WAIT"
                    if task["attempt_count"] < task["retry_policy"]["max_attempts"]
                    else "FAILED"
                )
                attempt_state = "RETRYABLE_FAILURE"
                if task["cancel_requested_at"] is not None:
                    state, attempt_state = "CANCELLED", "CANCELLED"
            elif outcome == "permanent":
                state, attempt_state = "FAILED", "PERMANENT_FAILURE"
            elif outcome == "cancelled":
                state, attempt_state = "CANCELLED", "CANCELLED"
            else:
                state, attempt_state = "UNCERTAIN", "UNCERTAIN"
            changes = {}
            if state == "RETRY_WAIT":
                changes["next_attempt_at"] = self._retry_wait_next_at(
                    task, at, proof=proof, error=error
                )
            event_payload = {"exit_proof": proof, "error": error, **(error_details or {})}
            task_state(conn, task, state, at, payload=event_payload, **changes)
            transition(attempt["status"], attempt_state, attempt=True)
            conn.execute(
                update(db.attempts)
                .where(db.attempts.c.id == attempt["id"])
                .values(
                    status=attempt_state,
                    phase="finished",
                    exit_confirmed=True,
                    ended_at=at,
                    result=result,
                    error=error,
                    **evidence,
                )
            )
            conn.execute(
                update(db.leases)
                .where(db.leases.c.attempt_id == attempt["id"], db.leases.c.released_at.is_(None))
                .values(released_at=at)
            )
            db.add_event(
                conn,
                task["id"],
                "attempt.finished",
                {"status": attempt_state, "exit_proof": proof},
                task_id=task["id"],
                attempt_id=attempt["id"],
                at=at,
            )
            if state == "SUCCEEDED" and task["cancel_requested_at"] is not None:
                db.add_event(
                    conn,
                    task["id"],
                    "task.cancel_not_effective",
                    task_id=task["id"],
                    attempt_id=attempt["id"],
                    at=at,
                )

    # ===== DirectoryOperation 共同执行所有者（与 Task 共用账号名额与代次规则） =====

    def _cascade_block_dependents(self, conn, parent_operation_id: str, reason: str, at: float):
        from upload_platform.application.service import cascade_block_dependents

        cascade_block_dependents(conn, parent_operation_id, reason, at)

    def _promote_dependents(self, conn, parent_operation_id: str, at: float):
        child_dirs = db.many(
            conn,
            select(db.directory_operations)
            .with_hint(db.directory_operations, "INDEXED BY dir_ops_waiting_parent", "sqlite")
            .where(
                db.WAITING_DIRS_PREDICATE,
                db.directory_operations.c.parent_operation_id == parent_operation_id,
            ),
        )
        for child_dir in child_dirs:
            directory_state(conn, child_dir, "QUEUED", at, payload={"parent_succeeded": True})
        child_tasks = db.many(
            conn,
            select(db.tasks)
            .with_hint(db.tasks, "INDEXED BY tasks_waiting_parent", "sqlite")
            .where(
                db.WAITING_TASKS_PREDICATE,
                db.tasks.c.parent_directory_operation_id == parent_operation_id,
            ),
        )
        for child_task in child_tasks:
            task_state(conn, child_task, "QUEUED", at, payload={"parent_succeeded": True})

    def claim_directory(self):
        if not self._has_due_queue_item(
            db.directory_operations, db.DUE_DIRS_PREDICATE, "dir_ops_claim_due"
        ):
            return None
        with self.database.transaction() as conn:
            at = self.clock()
            for op, slot in self._claim_candidates(conn, _DIRECTORY_CANDIDATES, at):
                state = op["settle_as"]
                if state is not None:
                    directory_state(conn, op, state, at)
                    self._cascade_block_dependents(
                        conn, op["id"], "parent_directory_" + state.lower(), at
                    )
                    continue
                account_id = op["account_id"]
                account_scope = "account:" + account_id
                dir_scope = "directory_operation:" + op["id"]
                if db.one(
                    conn,
                    select(db.leases).where(
                        db.leases.c.scope == dir_scope, db.leases.c.released_at.is_(None)
                    ),
                ):
                    continue
                fence = self.bump(conn, dir_scope, 0)
                account_fence = self.bump(conn, account_scope, slot)
                attempt = dict(
                    id=uid(),
                    operation_id=op["id"],
                    attempt_number=op["attempt_count"] + 1,
                    worker_id=self.worker_id,
                    status="CREATED",
                    phase="claimed",
                    execution_id=uid(),
                    fence=fence,
                    execution={},
                    permission_at=None,
                    exit_confirmed=False,
                    host_sequence=0,
                    result=None,
                    error=None,
                    recovery_owner=None,
                    recovery_generation=0,
                    recovery_expires=None,
                    started_at=at,
                    heartbeat_at=at,
                    ended_at=None,
                )
                conn.execute(insert(db.directory_attempts).values(**attempt))
                for scope, index, generation in [
                    (dir_scope, 0, fence),
                    (account_scope, slot, account_fence),
                ]:
                    conn.execute(
                        insert(db.leases).values(
                            scope=scope,
                            slot=index,
                            owner_kind="directory_operation",
                            attempt_id=None,
                            directory_attempt_id=attempt["id"],
                            generation=generation,
                            expires_at=at + self.config.lease_seconds,
                        )
                    )
                directory_state(
                    conn,
                    op,
                    "CLAIMED",
                    at,
                    attempt_count=attempt["attempt_number"],
                    current_attempt_id=attempt["id"],
                    fence=fence,
                )
                return attempt
        return None

    def owned_directory(self, conn, original, recovery=False):
        return self._owned(_DIR_TARGET, conn, original, recovery)

    def heartbeat_directory(self, attempt, recovery=False):
        self._heartbeat(_DIR_TARGET, attempt, recovery)

    def starting_directory(self, original, execution):
        return self._starting(_DIR_TARGET, original, execution)

    def process_identity_directory(self, original, execution):
        self._process_identity(_DIR_TARGET, original, execution)

    def baidu_accepted_directory(self, original, message):
        self._baidu_accepted(_DIR_TARGET, original, message)

    def baidu_permit_directory(self, original):
        return self._baidu_permit(_DIR_TARGET, original)

    def baidu_event_directory(self, original, message):
        self._baidu_event(_DIR_TARGET, original, message)

    def recovery_claim_directory(self, *, prechecked=False):
        if not prechecked and not self._has_active_attempt(
            db.directory_attempts, db.ACTIVE_DIR_ATTEMPTS_PREDICATE
        ):
            return None
        with self.database.transaction() as conn:
            at = self.clock()
            candidates = db.many(
                conn,
                select(db.directory_attempts)
                .where(db.ACTIVE_DIR_ATTEMPTS_PREDICATE)
                .order_by(db.directory_attempts.c.started_at),
            )
            for attempt in candidates:
                if self._inspection_paused(attempt):
                    continue
                if attempt["recovery_owner"]:
                    if attempt["recovery_expires"] > at:
                        continue
                else:
                    expired = db.one(
                        conn,
                        select(db.leases).where(
                            db.leases.c.directory_attempt_id == attempt["id"],
                            db.leases.c.released_at.is_(None),
                            db.leases.c.expires_at <= at,
                        ),
                    )
                    if not expired:
                        continue
                op = db.get(conn, db.directory_operations, attempt["operation_id"])
                if op["status"] != "RECOVERY_PENDING":
                    directory_state(conn, op, "RECOVERY_PENDING", at)
                values = {
                    "recovery_owner": self.worker_id,
                    "recovery_generation": attempt["recovery_generation"] + 1,
                    "recovery_expires": at + self.config.lease_seconds,
                }
                conn.execute(
                    update(db.directory_attempts)
                    .where(db.directory_attempts.c.id == attempt["id"])
                    .values(**values)
                )
                db.add_event(
                    conn,
                    op["id"],
                    "directory_recovery.claimed",
                    {"generation": values["recovery_generation"]},
                    directory_operation_id=op["id"],
                    directory_attempt_id=attempt["id"],
                    at=at,
                )
                return {**attempt, **values}
        return None

    def recovery_note_directory(self, original, reason):
        self._recovery_note(_DIR_TARGET, original, reason)

    def confirm_exit_directory(self, original, proof, *, recovery=False):
        self._confirm_exit(_DIR_TARGET, original, proof, recovery=recovery)

    def finish_directory(
        self,
        original,
        outcome,
        *,
        proof,
        result=None,
        recovered_receipt=None,
        error=None,
        error_details=None,
        recovery=False,
    ):
        if not proof:
            raise Problem("exit_unconfirmed", "没有目录执行树退出证据，不能释放名额", 409)
        with self.database.transaction() as conn:
            at = self.clock()
            op, attempt = self.owned_directory(conn, original, recovery)
            platform = op["snapshot"]["target"]["platform"]
            gdrive = platform == "gdrive"
            authorized = attempt["permission_at"]
            evidence = {}
            if proof == "create_process_rejected":
                self._validate_create_process_rejected(
                    recovery=recovery,
                    attempt=attempt,
                    authorized=authorized,
                    outcome=outcome,
                    result=result,
                    error=error,
                    message="进程未创建的证据与当前目录尝试不符",
                )
                evidence["execution"] = {**attempt["execution"], "exit_proof": proof}
                if op["cancel_requested_at"] is not None:
                    outcome = "cancelled"
            elif attempt["execution"] and not attempt["exit_confirmed"]:
                raise Problem("exit_unconfirmed", "必须独立确认目录引擎进程树退出", 409)
            if authorized is not None and result is None:
                if gdrive:
                    from upload_platform.adapters.gdrive.runtime import (
                        _has_uncleared_finalize_intent,
                    )
                else:
                    from upload_platform.adapters.baidu.runtime import (
                        _has_uncleared_finalize_intent,
                    )

                if outcome == "permanent":
                    raise Problem("unsafe_outcome", "已获许可的目录执行缺少永久失败结果证据", 409)
                if outcome in ("cancelled", "retryable") and _has_uncleared_finalize_intent(
                    attempt
                ):
                    raise Problem(
                        "unsafe_outcome",
                        "目录执行已观测到 mkdir 意图，缺少结果前禁止取消或重试",
                        409,
                    )
            if result is not None:
                if gdrive:
                    from upload_platform.adapters.gdrive.protocol import verify_result
                else:
                    from upload_platform.adapters.baidu.protocol import verify_result

                parsed = verify_result(
                    result, "directory_operation", attempt, attempt["execution"]["operation_id"]
                )
                if parsed.outcome != outcome:
                    raise Problem("invalid_result", "目录执行结果不能被改写为其他结论", 409)
            if (
                result and (result.get("error") or {}).get("code") == "CREDENTIAL_INVALID"
            ) or error == "CREDENTIAL_INVALID":
                from upload_platform.application.accounts import schedule_renewal

                schedule_renewal(conn, op["account_id"], attempt["execution"], at)

            op_changes = {}
            if outcome == "succeeded":
                if authorized is None:
                    raise Problem("invalid_success", "目录成功缺少执行许可证据", 409)
                if result is not None:
                    rc = result["receipt"]
                elif isinstance(recovered_receipt, dict):
                    if gdrive:
                        from upload_platform.adapters.gdrive.protocol import (
                            validate_gdrive_receipt as validate_dir_receipt,
                        )
                    else:
                        from upload_platform.adapters.baidu.protocol import (
                            validate_baidu_receipt as validate_dir_receipt,
                        )

                    try:
                        validate_dir_receipt(
                            recovered_receipt,
                            owner_kind="directory_operation",
                            operation_id=attempt["execution"].get("operation_id"),
                            expected_uid=attempt["execution"].get("expected_uid"),
                            remote_path=attempt["execution"].get("remote_path"),
                        )
                    except ValueError as exc:
                        raise Problem("invalid_success", "恢复的目录成功回执无效", 409) from exc
                    rc = recovered_receipt
                else:
                    raise Problem("invalid_success", "目录成功缺少结果证据", 409)
                state, attempt_state = "SUCCEEDED", "SUCCEEDED"
                op_changes.update(
                    result_source=rc["result_source"],
                    remote_fs_id=str(rc["remote_fs_id"]),
                    evidence=rc,
                )
            elif outcome == "retryable":
                state = (
                    "RETRY_WAIT"
                    if op["attempt_count"] < op["retry_policy"]["max_attempts"]
                    else "FAILED"
                )
                attempt_state = "RETRYABLE_FAILURE"
                if op["cancel_requested_at"] is not None:
                    state, attempt_state = "CANCELLED", "CANCELLED"
            elif outcome == "permanent":
                state, attempt_state = "FAILED", "PERMANENT_FAILURE"
            elif outcome == "cancelled":
                state, attempt_state = "CANCELLED", "CANCELLED"
            else:
                state, attempt_state = "UNCERTAIN", "UNCERTAIN"
            if state == "RETRY_WAIT":
                op_changes["next_attempt_at"] = self._retry_wait_next_at(
                    op, at, proof=proof, error=error
                )
            dir_event_payload = {"exit_proof": proof, "error": error, **(error_details or {})}
            directory_state(
                conn,
                op,
                state,
                at,
                payload=dir_event_payload,
                **op_changes,
            )
            transition(attempt["status"], attempt_state, attempt=True)
            conn.execute(
                update(db.directory_attempts)
                .where(db.directory_attempts.c.id == attempt["id"])
                .values(
                    status=attempt_state,
                    phase="finished",
                    exit_confirmed=True,
                    ended_at=at,
                    result=result,
                    error=error,
                    **evidence,
                )
            )
            conn.execute(
                update(db.leases)
                .where(
                    db.leases.c.directory_attempt_id == attempt["id"],
                    db.leases.c.released_at.is_(None),
                )
                .values(released_at=at)
            )
            db.add_event(
                conn,
                op["id"],
                "directory_attempt.finished",
                {"status": attempt_state, "exit_proof": proof},
                directory_operation_id=op["id"],
                directory_attempt_id=attempt["id"],
                at=at,
            )
            if state == "SUCCEEDED":
                self._promote_dependents(conn, op["id"], at)
                if op["cancel_requested_at"] is not None:
                    db.add_event(
                        conn,
                        op["id"],
                        "directory_operation.cancel_not_effective",
                        directory_operation_id=op["id"],
                        directory_attempt_id=attempt["id"],
                        at=at,
                    )
            elif state in ("FAILED", "UNCERTAIN", "CANCELLED", "EXPIRED", "BLOCKED"):
                self._cascade_block_dependents(
                    conn, op["id"], f"parent_directory_{state.lower()}", at
                )
