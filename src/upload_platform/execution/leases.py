import os

from sqlalchemy import Float, bindparam, case, insert, select, text, tuple_, update

from upload_platform.application.service import directory_state, task_state
from upload_platform.domain.core import Problem, uid, now, transition, ACTIVE_ATTEMPTS
from upload_platform.infrastructure import database as db
from upload_platform.infrastructure.windows import boot_id


_CLAIM_PAGE_SIZE = 64
# 使用与局部唯一索引 one_active_*attempt 完全一致的字面量谓词，确保 SQLite 走索引而非全表扫描。
_ACTIVE_ATTEMPTS_PREDICATE = text("attempts.status IN ('CREATED', 'STARTING', 'RUNNING')")
_ACTIVE_DIR_ATTEMPTS_PREDICATE = text(
    "directory_attempts.status IN ('CREATED', 'STARTING', 'RUNNING')"
)


def _candidate_query(table):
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
        .where(
            c.status.in_(["QUEUED", "RETRY_WAIT"]),
            c.next_attempt_at <= at,
            c.scheduled_at <= at,
        )
        .order_by(*order)
        .limit(_CLAIM_PAGE_SIZE)
    )


_TASK_CANDIDATES = _candidate_query(db.tasks)
_DIRECTORY_CANDIDATES = _candidate_query(db.directory_operations)


class ExecutionStore:
    def __init__(self, database, worker_id=None, clock=now):
        self.database, self.config, self.clock = database, database.config, clock
        self.worker_id = worker_id or uid()

    def register(self):
        boot = boot_id()
        with self.database.transaction() as conn:
            conn.execute(
                insert(db.workers).values(
                    id=self.worker_id,
                    boot_id=boot,
                    pid=os.getpid(),
                    heartbeat_at=self.clock(),
                    status="RUNNING",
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

    def _has_due_queue_item(self, table):
        """先经轻量只读探查确认存在到期候选，空队列时避免争抢 SQLite 全局写锁。
        此处不预读账号与租约表，确保锁边界复查与受阻账号读取次数约定不变。
        """
        c = table.c
        at = self.clock()
        with self.database.read() as conn:
            return (
                conn.scalar(
                    select(c.id)
                    .where(
                        c.status.in_(["QUEUED", "RETRY_WAIT"]),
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
        predicate = _ACTIVE_DIR_ATTEMPTS_PREDICATE if directory else _ACTIVE_ATTEMPTS_PREDICATE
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
        if not self._has_due_queue_item(db.tasks):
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
                            id=uid(),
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

    def owned(self, conn, original, recovery=False):
        at = self.clock()
        attempt = db.get(conn, db.attempts, original["id"])
        task = db.get(conn, db.tasks, attempt["task_id"])
        valid = (
            attempt["status"] in ACTIVE_ATTEMPTS
            and task["current_attempt_id"] == attempt["id"]
            and task["fence"] == original["fence"]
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
                    db.leases.c.attempt_id == attempt["id"], db.leases.c.released_at.is_(None)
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
            raise Problem("execution_fenced", "执行所有权已失效，禁止提交或授权新动作", 409)
        return task, attempt

    def heartbeat(self, attempt, recovery=False):
        with self.database.transaction() as conn:
            at = self.clock()
            self.owned(conn, attempt, recovery)
            if recovery:
                conn.execute(
                    update(db.attempts)
                    .where(db.attempts.c.id == attempt["id"])
                    .values(recovery_expires=at + self.config.lease_seconds)
                )
            else:
                conn.execute(
                    update(db.leases)
                    .where(
                        db.leases.c.attempt_id == attempt["id"], db.leases.c.released_at.is_(None)
                    )
                    .values(expires_at=at + self.config.lease_seconds)
                )
                conn.execute(
                    update(db.attempts)
                    .where(db.attempts.c.id == attempt["id"])
                    .values(heartbeat_at=at)
                )

    def starting(self, original, execution):
        with self.database.transaction() as conn:
            task, attempt = self.owned(conn, original)
            if task["cancel_requested_at"]:
                return False
            task_state(conn, task, "VALIDATING", self.clock())
            transition(attempt["status"], "STARTING", attempt=True)
            conn.execute(
                update(db.attempts)
                .where(db.attempts.c.id == attempt["id"])
                .values(status="STARTING", phase="execution_intent", execution=execution)
            )
            db.add_event(
                conn,
                task["id"],
                "attempt.starting",
                task_id=task["id"],
                attempt_id=attempt["id"],
                at=self.clock(),
            )
            return True

    def process_identity(self, original, execution):
        with self.database.transaction() as conn:
            self.owned(conn, original)
            conn.execute(
                update(db.attempts)
                .where(db.attempts.c.id == original["id"])
                .values(execution=execution, phase="process_recorded")
            )
        if execution.get("adapter") == "baidu":
            from upload_platform.execution.job_observer import retain_job

            retain_job(self.database, original["id"])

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
            observed = dict(attempt["execution"].get("observed_events", {}))
            key = str(message.sequence)
            value = message.model_dump()
            if key in observed:
                if observed[key] != value:
                    raise Problem("host_sequence", "同序号事件内容冲突", 409)
                return
            if message.sequence <= attempt["host_sequence"]:
                raise Problem("host_sequence", "阶段事件序号倒退", 409)
            observed[key] = value
            conn.execute(
                update(db.attempts)
                .where(db.attempts.c.id == attempt["id"])
                .values(
                    host_sequence=message.sequence,
                    phase=message.phase,
                    execution={**attempt["execution"], "observed_events": observed},
                )
            )
            db.add_event(
                conn,
                task["id"],
                "engine.progress",
                {"sequence": message.sequence, "phase": message.phase},
                task_id=task["id"],
                attempt_id=attempt["id"],
                at=self.clock(),
            )

    def baidu_accepted(self, original, message):
        from upload_platform.adapters.baidu.protocol import verify_identity

        with self.database.transaction() as conn:
            task, attempt = self.owned(conn, original)
            operation_id = attempt["execution"]["operation_id"]
            verify_identity(message, "task", attempt, operation_id)
            if (
                message.type != "progress"
                or message.phase != "accepted"
                or message.sequence != 1
                or attempt["status"] != "STARTING"
                or attempt["execution"].get("accepted")
                or attempt["permission_at"] is not None
            ):
                raise Problem("invalid_handshake", "百度引擎受理阶段无效", 409)
            at = self.clock()
            observed = dict(attempt["execution"].get("observed_events", {}))
            observed[str(message.sequence)] = message.model_dump()
            conn.execute(
                update(db.attempts)
                .where(db.attempts.c.id == attempt["id"])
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
            db.add_event(
                conn,
                task["id"],
                "engine.accepted",
                {"sequence": message.sequence, "details": message.details or {}},
                task_id=task["id"],
                attempt_id=attempt["id"],
                at=at,
            )

    def baidu_permit(self, original):
        with self.database.transaction() as conn:
            task, attempt = self.owned(conn, original)
            if task["cancel_requested_at"] is not None:
                return False
            if not attempt["execution"].get("accepted") or attempt["permission_at"] is not None:
                raise Problem("invalid_handshake", "百度引擎未完成受理或已授予许可", 409)
            at = self.clock()
            task_state(conn, task, "RUNNING", at)
            transition(attempt["status"], "RUNNING", attempt=True)
            conn.execute(
                update(db.attempts)
                .where(db.attempts.c.id == attempt["id"])
                .values(status="RUNNING", phase="permitted", permission_at=at)
            )
            db.add_event(
                conn,
                task["id"],
                "attempt.permitted",
                {"operation_id": attempt["execution"]["operation_id"]},
                task_id=task["id"],
                attempt_id=attempt["id"],
                at=at,
            )
            return True

    def baidu_event(self, original, message):
        from upload_platform.adapters.baidu.protocol import verify_identity

        with self.database.transaction() as conn:
            task, attempt = self.owned(conn, original)
            operation_id = attempt["execution"]["operation_id"]
            verify_identity(message, "task", attempt, operation_id)
            if message.type != "progress" or message.phase == "accepted":
                raise Problem("host_phase", "百度任务阶段消息类型无效", 409)
            if attempt["permission_at"] is None and message.phase != "finished":
                raise Problem("host_phase", "百度任务未获执行许可不能报告执行进度", 409)
            observed = dict(attempt["execution"].get("observed_events", {}))
            key = str(message.sequence)
            value = message.model_dump()
            if key in observed:
                if observed[key] != value:
                    raise Problem("host_sequence", "同序号事件内容冲突", 409)
                return
            if message.sequence <= attempt["host_sequence"]:
                raise Problem("host_sequence", "阶段事件序号倒退", 409)
            at = self.clock()
            observed[key] = value
            conn.execute(
                update(db.attempts)
                .where(db.attempts.c.id == attempt["id"])
                .values(
                    host_sequence=message.sequence,
                    phase=message.phase,
                    execution={**attempt["execution"], "observed_events": observed},
                )
            )
            eo_updates = {"updated_at": at}
            if message.phase in ("precreate_intent", "create_intent"):
                eo_updates["finalize_intent"] = message.phase
            elif message.phase in ("uploading_chunks", "finished"):
                eo_updates["finalize_intent"] = None
            conn.execute(
                update(db.engine_operations)
                .where(db.engine_operations.c.id == operation_id)
                .values(**eo_updates)
            )
            db.add_event(
                conn,
                task["id"],
                "engine.progress",
                {
                    "sequence": message.sequence,
                    "phase": message.phase,
                    "details": message.details or {},
                },
                task_id=task["id"],
                attempt_id=attempt["id"],
                at=at,
            )

    def await_baidu_inspection(self, original, *, directory, recovery=False):
        owned = self.owned_directory if directory else self.owned
        change_state = directory_state if directory else task_state
        table = db.directory_attempts if directory else db.attempts
        with self.database.transaction() as conn:
            owner, attempt = owned(conn, original, recovery)
            if not attempt["exit_confirmed"] or attempt["execution"].get("adapter") != "baidu":
                raise Problem("exit_unconfirmed", "尚无百度执行树退出证明", 409)
            if owner["status"] != "RECOVERY_PENDING":
                change_state(conn, owner, "RECOVERY_PENDING", self.clock())
            if attempt["error"] != "baidu_inspect_pending":
                conn.execute(
                    update(table)
                    .where(table.c.id == attempt["id"])
                    .values(error="baidu_inspect_pending")
                )

    def _inspection_paused(self, attempt):
        return (
            attempt["error"] == "baidu_inspect_pending"
            and attempt["exit_confirmed"]
            and attempt["execution"].get("adapter") == "baidu"
            and self.config.engine_reason("baidu") == "engine_unavailable"
        )

    def recovery_claim(self, *, prechecked=False):
        if not prechecked and not self._has_active_attempt(db.attempts, _ACTIVE_ATTEMPTS_PREDICATE):
            return None
        with self.database.transaction() as conn:
            at = self.clock()
            candidates = db.many(
                conn,
                select(db.attempts)
                .where(_ACTIVE_ATTEMPTS_PREDICATE)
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
        with self.database.transaction() as conn:
            task, attempt = self.owned(conn, original, True)
            self._delay_stalled_recovery(conn, db.attempts, attempt, reason)
            if attempt["error"] != reason:
                conn.execute(
                    update(db.attempts)
                    .where(db.attempts.c.id == attempt["id"])
                    .values(error=reason)
                )
                db.add_event(
                    conn,
                    task["id"],
                    "recovery.blocked",
                    {"reason": reason},
                    task_id=task["id"],
                    attempt_id=attempt["id"],
                    at=self.clock(),
                )

    def _delay_stalled_recovery(self, conn, table, attempt, reason):
        if (
            attempt["execution"].get("adapter") == "baidu"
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
        """Persist an observed exit before losing the live Job handle; retain both slots."""
        if proof not in ("job_empty_and_host_exited", "previous_boot_exited"):
            raise Problem("exit_unconfirmed", "缺少可靠执行树退出证据", 409)
        with self.database.transaction() as conn:
            task, attempt = self.owned(conn, original, recovery)
            if attempt["exit_confirmed"]:
                return
            conn.execute(
                update(db.attempts)
                .where(db.attempts.c.id == attempt["id"])
                .values(
                    exit_confirmed=True,
                    execution={**attempt["execution"], "exit_proof": proof},
                )
            )
            db.add_event(
                conn,
                task["id"],
                "attempt.exit_confirmed",
                {"proof": proof},
                task_id=task["id"],
                attempt_id=attempt["id"],
                at=self.clock(),
            )

    def finish(
        self,
        original,
        outcome,
        *,
        proof,
        result=None,
        recovered_receipt=None,
        error=None,
        recovery=False,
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
            fake = platform == "fake"
            if not (bilibili or baidu or fake):
                raise Problem("unsupported_platform", f"不支持平台 {platform} 的执行收尾", 409)
            authorized = attempt["handed_off_at"] if bilibili else attempt["permission_at"]
            evidence = {}
            if bilibili:
                if proof == "create_process_rejected":
                    if (
                        recovery
                        or attempt["phase"] != "execution_intent"
                        or authorized is not None
                        or attempt["execution"].get("pid") is not None
                        or outcome != "permanent"
                        or result is not None
                    ):
                        raise Problem("unsafe_outcome", "进程未创建的证据与当前尝试不符", 409)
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
            elif baidu:
                from upload_platform.adapters.baidu.runtime import _has_uncleared_finalize_intent

                if proof == "create_process_rejected":
                    if (
                        recovery
                        or attempt["phase"] != "execution_intent"
                        or authorized is not None
                        or attempt["execution"].get("pid") is not None
                        or outcome != "permanent"
                        or result is not None
                    ):
                        raise Problem("unsafe_outcome", "进程未创建的证据与当前尝试不符", 409)
                    evidence["execution"] = {**attempt["execution"], "exit_proof": proof}
                    if task["cancel_requested_at"] is not None:
                        outcome = "cancelled"
                elif attempt["execution"] and not attempt["exit_confirmed"]:
                    raise Problem("exit_unconfirmed", "必须独立确认百度引擎进程树退出", 409)
                if authorized is not None and result is None:
                    if outcome == "permanent":
                        raise Problem(
                            "unsafe_outcome", "已获许可的百度执行缺少永久失败结果证据", 409
                        )
                    if outcome in ("cancelled", "retryable") and _has_uncleared_finalize_intent(
                        attempt
                    ):
                        raise Problem(
                            "unsafe_outcome",
                            "百度执行已观测到未决成品意图，缺少结果前禁止取消或重试",
                            409,
                        )
            if result is not None:
                if bilibili:
                    from upload_platform.adapters.bilibili.protocol import verify_result

                    parsed = verify_result(result, attempt)
                elif baidu:
                    from upload_platform.adapters.baidu.protocol import verify_result

                    op_id = attempt["execution"].get("operation_id")
                    if not op_id:
                        raise Problem(
                            "platform_execution_not_implemented",
                            "百度执行记录缺少 operation_id，拒绝伪造结果",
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
            if (bilibili or baidu) and (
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
                elif baidu and isinstance(recovered_receipt, dict):
                    from upload_platform.adapters.baidu.protocol import validate_baidu_receipt

                    op_id = attempt["execution"].get("operation_id")
                    expected_uid = attempt["execution"].get("expected_uid")
                    try:
                        validate_baidu_receipt(
                            recovered_receipt,
                            owner_kind="task",
                            operation_id=op_id,
                            expected_uid=expected_uid,
                            remote_path=attempt["execution"].get("remote_path"),
                        )
                    except ValueError as exc:
                        raise Problem("invalid_success", "恢复的百度成功回执证据无效", 409) from exc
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
                changes["next_attempt_at"] = (
                    at + task["retry_policy"]["retry_delays_seconds"][task["attempt_count"] - 1]
                )
            task_state(
                conn, task, state, at, payload={"exit_proof": proof, "error": error}, **changes
            )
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
            select(db.directory_operations).where(
                db.directory_operations.c.parent_operation_id == parent_operation_id,
                db.directory_operations.c.status == "WAITING_DEPENDENCY",
            ),
        )
        for child_dir in child_dirs:
            directory_state(conn, child_dir, "QUEUED", at, payload={"parent_succeeded": True})
        child_tasks = db.many(
            conn,
            select(db.tasks).where(
                db.tasks.c.parent_directory_operation_id == parent_operation_id,
                db.tasks.c.status == "WAITING_DEPENDENCY",
            ),
        )
        for child_task in child_tasks:
            task_state(conn, child_task, "QUEUED", at, payload={"parent_succeeded": True})

    def claim_directory(self):
        if not self._has_due_queue_item(db.directory_operations):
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
                            id=uid(),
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
        at = self.clock()
        attempt = db.get(conn, db.directory_attempts, original["id"])
        op = db.get(conn, db.directory_operations, attempt["operation_id"])
        valid = (
            attempt["status"] in ACTIVE_ATTEMPTS
            and op["current_attempt_id"] == attempt["id"]
            and op["fence"] == original["fence"]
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
                    db.leases.c.directory_attempt_id == attempt["id"],
                    db.leases.c.released_at.is_(None),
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
            raise Problem("execution_fenced", "目录执行所有权已失效，禁止提交或授权新动作", 409)
        return op, attempt

    def heartbeat_directory(self, attempt, recovery=False):
        with self.database.transaction() as conn:
            at = self.clock()
            self.owned_directory(conn, attempt, recovery)
            if recovery:
                conn.execute(
                    update(db.directory_attempts)
                    .where(db.directory_attempts.c.id == attempt["id"])
                    .values(recovery_expires=at + self.config.lease_seconds)
                )
            else:
                conn.execute(
                    update(db.leases)
                    .where(
                        db.leases.c.directory_attempt_id == attempt["id"],
                        db.leases.c.released_at.is_(None),
                    )
                    .values(expires_at=at + self.config.lease_seconds)
                )
                conn.execute(
                    update(db.directory_attempts)
                    .where(db.directory_attempts.c.id == attempt["id"])
                    .values(heartbeat_at=at)
                )

    def starting_directory(self, original, execution):
        with self.database.transaction() as conn:
            op, attempt = self.owned_directory(conn, original)
            if op["cancel_requested_at"]:
                return False
            directory_state(conn, op, "VALIDATING", self.clock())
            transition(attempt["status"], "STARTING", attempt=True)
            conn.execute(
                update(db.directory_attempts)
                .where(db.directory_attempts.c.id == attempt["id"])
                .values(status="STARTING", phase="execution_intent", execution=execution)
            )
            db.add_event(
                conn,
                op["id"],
                "directory_attempt.starting",
                directory_operation_id=op["id"],
                directory_attempt_id=attempt["id"],
                at=self.clock(),
            )
            return True

    def process_identity_directory(self, original, execution):
        with self.database.transaction() as conn:
            self.owned_directory(conn, original)
            conn.execute(
                update(db.directory_attempts)
                .where(db.directory_attempts.c.id == original["id"])
                .values(execution=execution, phase="process_recorded")
            )
        if execution.get("adapter") == "baidu":
            from upload_platform.execution.job_observer import retain_job

            retain_job(self.database, original["id"])

    def baidu_accepted_directory(self, original, message):
        from upload_platform.adapters.baidu.protocol import verify_identity

        with self.database.transaction() as conn:
            op, attempt = self.owned_directory(conn, original)
            operation_id = attempt["execution"]["operation_id"]
            verify_identity(message, "directory_operation", attempt, operation_id)
            if (
                message.type != "progress"
                or message.phase != "accepted"
                or message.sequence != 1
                or attempt["status"] != "STARTING"
                or attempt["execution"].get("accepted")
                or attempt["permission_at"] is not None
            ):
                raise Problem("invalid_handshake", "百度目录操作受理阶段无效", 409)
            at = self.clock()
            observed = dict(attempt["execution"].get("observed_events", {}))
            observed[str(message.sequence)] = message.model_dump()
            conn.execute(
                update(db.directory_attempts)
                .where(db.directory_attempts.c.id == attempt["id"])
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
            db.add_event(
                conn,
                op["id"],
                "directory_engine.accepted",
                {"sequence": message.sequence, "details": message.details or {}},
                directory_operation_id=op["id"],
                directory_attempt_id=attempt["id"],
                at=at,
            )

    def baidu_permit_directory(self, original):
        with self.database.transaction() as conn:
            op, attempt = self.owned_directory(conn, original)
            if op["cancel_requested_at"] is not None:
                return False
            if not attempt["execution"].get("accepted") or attempt["permission_at"] is not None:
                raise Problem("invalid_handshake", "百度目录操作未完成受理或已授予许可", 409)
            at = self.clock()
            directory_state(conn, op, "RUNNING", at)
            transition(attempt["status"], "RUNNING", attempt=True)
            conn.execute(
                update(db.directory_attempts)
                .where(db.directory_attempts.c.id == attempt["id"])
                .values(status="RUNNING", phase="permitted", permission_at=at)
            )
            db.add_event(
                conn,
                op["id"],
                "directory_attempt.permitted",
                {"operation_id": attempt["execution"]["operation_id"]},
                directory_operation_id=op["id"],
                directory_attempt_id=attempt["id"],
                at=at,
            )
            return True

    def baidu_event_directory(self, original, message):
        from upload_platform.adapters.baidu.protocol import verify_identity

        with self.database.transaction() as conn:
            op, attempt = self.owned_directory(conn, original)
            operation_id = attempt["execution"]["operation_id"]
            verify_identity(message, "directory_operation", attempt, operation_id)
            if message.type != "progress" or message.phase == "accepted":
                raise Problem("host_phase", "百度目录操作阶段消息类型无效", 409)
            if attempt["permission_at"] is None and message.phase != "finished":
                raise Problem("host_phase", "百度目录操作未获许可不能报告执行进度", 409)
            observed = dict(attempt["execution"].get("observed_events", {}))
            key = str(message.sequence)
            value = message.model_dump()
            if key in observed:
                if observed[key] != value:
                    raise Problem("host_sequence", "同序号事件内容冲突", 409)
                return
            if message.sequence <= attempt["host_sequence"]:
                raise Problem("host_sequence", "阶段事件序号倒退", 409)
            at = self.clock()
            observed[key] = value
            conn.execute(
                update(db.directory_attempts)
                .where(db.directory_attempts.c.id == attempt["id"])
                .values(
                    host_sequence=message.sequence,
                    phase=message.phase,
                    execution={**attempt["execution"], "observed_events": observed},
                )
            )
            eo_updates = {"updated_at": at}
            if message.phase == "mkdir_intent":
                eo_updates["finalize_intent"] = message.phase
            elif message.phase == "finished":
                eo_updates["finalize_intent"] = None
            conn.execute(
                update(db.engine_operations)
                .where(db.engine_operations.c.id == operation_id)
                .values(**eo_updates)
            )
            db.add_event(
                conn,
                op["id"],
                "directory_engine.progress",
                {
                    "sequence": message.sequence,
                    "phase": message.phase,
                    "details": message.details or {},
                },
                directory_operation_id=op["id"],
                directory_attempt_id=attempt["id"],
                at=at,
            )

    def recovery_claim_directory(self, *, prechecked=False):
        if not prechecked and not self._has_active_attempt(
            db.directory_attempts, _ACTIVE_DIR_ATTEMPTS_PREDICATE
        ):
            return None
        with self.database.transaction() as conn:
            at = self.clock()
            candidates = db.many(
                conn,
                select(db.directory_attempts)
                .where(_ACTIVE_DIR_ATTEMPTS_PREDICATE)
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
        with self.database.transaction() as conn:
            op, attempt = self.owned_directory(conn, original, True)
            self._delay_stalled_recovery(conn, db.directory_attempts, attempt, reason)
            if attempt["error"] != reason:
                conn.execute(
                    update(db.directory_attempts)
                    .where(db.directory_attempts.c.id == attempt["id"])
                    .values(error=reason)
                )
                db.add_event(
                    conn,
                    op["id"],
                    "directory_recovery.blocked",
                    {"reason": reason},
                    directory_operation_id=op["id"],
                    directory_attempt_id=attempt["id"],
                    at=self.clock(),
                )

    def confirm_exit_directory(self, original, proof, *, recovery=False):
        if proof not in ("job_empty_and_host_exited", "previous_boot_exited"):
            raise Problem("exit_unconfirmed", "缺少可靠目录执行树退出证据", 409)
        with self.database.transaction() as conn:
            op, attempt = self.owned_directory(conn, original, recovery)
            if attempt["exit_confirmed"]:
                return
            conn.execute(
                update(db.directory_attempts)
                .where(db.directory_attempts.c.id == attempt["id"])
                .values(
                    exit_confirmed=True,
                    execution={**attempt["execution"], "exit_proof": proof},
                )
            )
            db.add_event(
                conn,
                op["id"],
                "directory_attempt.exit_confirmed",
                {"proof": proof},
                directory_operation_id=op["id"],
                directory_attempt_id=attempt["id"],
                at=self.clock(),
            )

    def finish_directory(
        self,
        original,
        outcome,
        *,
        proof,
        result=None,
        recovered_receipt=None,
        error=None,
        recovery=False,
    ):
        if not proof:
            raise Problem("exit_unconfirmed", "没有目录执行树退出证据，不能释放名额", 409)
        with self.database.transaction() as conn:
            at = self.clock()
            op, attempt = self.owned_directory(conn, original, recovery)
            authorized = attempt["permission_at"]
            evidence = {}
            if proof == "create_process_rejected":
                if (
                    recovery
                    or attempt["phase"] != "execution_intent"
                    or authorized is not None
                    or attempt["execution"].get("pid") is not None
                    or outcome != "permanent"
                    or result is not None
                ):
                    raise Problem("unsafe_outcome", "进程未创建的证据与当前目录尝试不符", 409)
                evidence["execution"] = {**attempt["execution"], "exit_proof": proof}
                if op["cancel_requested_at"] is not None:
                    outcome = "cancelled"
            elif attempt["execution"] and not attempt["exit_confirmed"]:
                raise Problem("exit_unconfirmed", "必须独立确认目录引擎进程树退出", 409)
            if authorized is not None and result is None:
                from upload_platform.adapters.baidu.runtime import _has_uncleared_finalize_intent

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
                    from upload_platform.adapters.baidu.protocol import validate_baidu_receipt

                    try:
                        validate_baidu_receipt(
                            recovered_receipt,
                            owner_kind="directory_operation",
                            operation_id=attempt["execution"].get("operation_id"),
                            expected_uid=attempt["execution"].get("expected_uid"),
                            remote_path=attempt["execution"].get("remote_path"),
                        )
                    except ValueError as exc:
                        raise Problem("invalid_success", "恢复的百度目录成功回执无效", 409) from exc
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
                op_changes["next_attempt_at"] = (
                    at + op["retry_policy"]["retry_delays_seconds"][op["attempt_count"] - 1]
                )
            directory_state(
                conn,
                op,
                state,
                at,
                payload={"exit_proof": proof, "error": error},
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
