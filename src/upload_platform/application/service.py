from hashlib import blake2b
import json
from pathlib import Path
from uuid import UUID

from sqlalchemy import func, insert, literal_column, select, update

from upload_platform.adapters.baidu.protocol import (
    REMOTE_FS_ID_PATTERN as BAIDU_REMOTE_FS_ID_PATTERN,
)
from upload_platform.adapters.gdrive.protocol import GDRIVE_REMOTE_FS_ID_PATTERN
from upload_platform.adapters.registry import get_platform
from upload_platform.application.contracts import (
    RESERVED_DIRECTORY_LOGICAL_ID,
    Registration,
    CollectionRetry,
    DirectoryResolutionRequest,
    Manifest,
    Submission,
    ResolutionRequest,
    SchedulePatch,
)
from upload_platform.application.manifest import validate_manifest
from upload_platform.application import collections
from upload_platform.application.submissions import SubmissionPaths, read_submission_manifest
from upload_platform.domain.core import (
    Problem,
    uid,
    now,
    canonical,
    timestamp,
    aggregate,
    aggregate_counts,
    TERMINAL,
    DEFINITE,
    transition,
)
from upload_platform.infrastructure import database as db
from upload_platform.infrastructure.files import lexical_root, read_manifest


def normalized_request(model):
    # PATCH omission means retain; explicit null means clear (or fail validation).
    value = model.model_dump(mode="json")
    if isinstance(model, Submission) and model.expected_version is None:
        # Existing persisted inline requests predate the optional file binding.
        for field in ("manifest_path", "asset_root", "expected_version"):
            value.pop(field)
    if isinstance(model, SubmissionPaths) and not model.assets_verified:
        # 兼容升级前落库的自动提交幂等记录（不含默认 assets_verified=False）
        value.pop("assets_verified", None)
    if isinstance(model, CollectionRetry):
        return model.model_dump(mode="json", exclude_none=True)  # Preserve existing {} replay keys.
    if isinstance(model, SchedulePatch) or model.__class__.__name__ == "AccountPreferences":
        # Only top-level fields are partial; a supplied retry policy is a complete value.
        value = {name: value[name] for name in model.model_fields_set}
    if hasattr(model, "manifest") and model.manifest is not None:
        value["manifest"] = model.manifest.normalized()
    for key in ("directory", "parent_directory"):
        if value.get(key) is not None:
            value[key] = lexical_root(value[key])
    return value


def task_state(conn, task, state, at, *, payload=None, **changes):
    transition(task["status"], state)
    values = {"status": state, "version": task["version"] + 1, "updated_at": at, **changes}
    if state in TERMINAL:
        values["completed_at"] = at
    result = conn.execute(
        update(db.tasks)
        .where(db.tasks.c.id == task["id"], db.tasks.c.version == task["version"])
        .values(**values)
    )
    if result.rowcount != 1:
        raise Problem("version_conflict", "任务版本已经改变", 409)
    db.add_event(
        conn,
        task["id"],
        "task." + state.lower(),
        payload,
        task_id=task["id"],
        attempt_id=values.get("current_attempt_id", task["current_attempt_id"]),
        at=at,
    )
    return {**task, **values}


def directory_state(conn, operation, state, at, *, payload=None, **changes):
    transition(operation["status"], state, directory=True)
    values = {"status": state, "version": operation["version"] + 1, "updated_at": at, **changes}
    if state in TERMINAL:
        values["completed_at"] = at
    result = conn.execute(
        update(db.directory_operations)
        .where(
            db.directory_operations.c.id == operation["id"],
            db.directory_operations.c.version == operation["version"],
        )
        .values(**values)
    )
    if result.rowcount != 1:
        raise Problem("version_conflict", "目录操作版本已经改变", 409)
    db.add_event(
        conn,
        operation["id"],
        "directory_operation." + state.lower(),
        payload,
        directory_operation_id=operation["id"],
        directory_attempt_id=values.get("current_attempt_id", operation["current_attempt_id"]),
        at=at,
    )
    return {**operation, **values}


def cascade_block_dependents(conn, parent_operation_id: str, reason: str, at: float) -> None:
    """父目录终态失败/取消/过期/不确定/阻塞时，按层批量级联将下级 WAITING_DEPENDENCY 目录与文件标记为 BLOCKED。"""
    frontier = [parent_operation_id]
    visited = {parent_operation_id}
    while frontier:
        child_dirs = db.many_in(
            conn,
            select(db.directory_operations)
            .with_hint(db.directory_operations, "INDEXED BY dir_ops_waiting_parent", "sqlite")
            .where(db.WAITING_DIRS_PREDICATE),
            db.directory_operations.c.parent_operation_id,
            frontier,
        )
        next_frontier = []
        for child_dir in child_dirs:
            directory_state(
                conn,
                child_dir,
                "BLOCKED",
                at,
                payload={"blocked_reason": reason},
                blocked_reason=reason,
            )
            if child_dir["id"] not in visited:
                visited.add(child_dir["id"])
                next_frontier.append(child_dir["id"])
        child_tasks = db.many_in(
            conn,
            select(db.tasks)
            .with_hint(db.tasks, "INDEXED BY tasks_waiting_parent", "sqlite")
            .where(db.WAITING_TASKS_PREDICATE),
            db.tasks.c.parent_directory_operation_id,
            frontier,
        )
        for child_task in child_tasks:
            snap = {**child_task["snapshot"], "blocked_reason": reason}
            task_state(
                conn,
                child_task,
                "BLOCKED",
                at,
                payload={"blocked_reason": reason},
                snapshot=snap,
            )
        frontier = next_frontier


def _dependency_initial_state(parent_status: str | None) -> tuple[str, str | None]:
    if parent_status is None or parent_status == "SUCCEEDED":
        return "QUEUED", None
    if parent_status in ("FAILED", "UNCERTAIN", "CANCELLED", "EXPIRED", "BLOCKED"):
        return "BLOCKED", f"parent_directory_{parent_status.lower()}"
    return "WAITING_DEPENDENCY", None


def _input_digest(frozen_input: dict) -> str:
    return blake2b(canonical(frozen_input).encode("utf-8"), digest_size=32).hexdigest()


class Service:
    def __init__(self, database, clock=now, fault=None):
        self.database, self.clock = database, clock
        self.fault = fault or (lambda point: None)

    @staticmethod
    def receipt_record(conn, scope, key):
        return db.one(
            conn,
            select(db.idempotency).where(
                db.idempotency.c.scope == scope, db.idempotency.c.key == key
            ),
        )

    def replay(self, conn, scope, key, request):
        record = self.receipt_record(conn, scope, key)
        if record:
            if record["request"] != request:
                raise Problem("idempotency_conflict", "相同 Key 的请求正文不同", 409)
            return record["http_status"], record["response"]
        return None

    def mutate(self, scope, key, model, prepare, action, status=200):
        try:
            key = str(UUID(key))
        except (ValueError, TypeError, AttributeError) as exc:
            raise Problem("invalid_key", "修改请求必须提供 UUID Idempotency-Key", 400) from exc
        request = canonical(normalized_request(model))
        with self.database.read() as conn:
            existing = self.replay(conn, scope, key, request)
        if existing is not None:
            return existing
        try:
            prepared = prepare()
        except Problem:
            with self.database.read() as conn:
                existing = self.replay(conn, scope, key, request)
            if existing is not None:
                return existing
            raise
        with self.database.transaction() as conn:
            existing = self.replay(conn, scope, key, request)
            if existing is not None:
                return existing
            response = action(conn, prepared)
            self.fault("before_idempotency")
            conn.execute(
                insert(db.idempotency).values(
                    id=uid(),
                    scope=scope,
                    key=key,
                    request=request,
                    http_status=status,
                    response=response,
                )
            )
            self.fault("before_commit")
        self.fault("after_commit")
        return status, response

    def prepare_work(
        self,
        directory,
        manifest,
        *,
        fixed_root=False,
        selection=None,
        raw_asset_root=None,
        progress=None,
        verify_assets: bool = True,
        verified_assets: dict[str, dict] | None = None,
    ):
        prepared = validate_manifest(
            directory,
            manifest,
            fixed_root=fixed_root,
            selection=selection,
            raw_asset_root=raw_asset_root,
            progress=progress,
            verify_assets=verify_assets,
            verified_assets=verified_assets,
        )
        if progress:
            progress("finalize")
        with self.database.read() as conn:
            accounts = db.many(conn, select(db.accounts))
        for unit in prepared["manifest"]["upload_units"]:
            seen = set()
            for target in unit["targets"]:
                spec = get_platform(target["platform"])
                if unit["mode"] not in spec.allowed_modes:
                    raise Problem(
                        "invalid_manifest",
                        f"平台 {spec.id} 不支持单元模式 {unit['mode']}",
                    )
                account = next(
                    (
                        a
                        for a in accounts
                        if target["account"] in (a["id"], a["reference"])
                        and a["platform"] == target["platform"]
                    ),
                    None,
                )
                if account is None:
                    raise Problem("invalid_account", "目标账号不存在或不可用")
                identity = (target["platform"], account["id"])
                if target["enabled"] and identity in seen:
                    raise Problem("duplicate_target", "目标账号解析后重复")
                if target["enabled"]:
                    seen.add(identity)
                target["account_id"] = account["id"]
                if target["enabled"] and not account["enabled"]:
                    raise Problem("invalid_account", "目标账号已手动停用", 409)
                spec.bind_account(account, target)
        # Expanded targets refer to the same objects in the normalized manifest.
        capabilities = {}

        def validate(item, directory=False):
            platform = item["target"]["platform"]
            spec = get_platform(platform)
            deployment = getattr(self.database.config, platform, None)
            if deployment and platform not in capabilities:
                capabilities[platform] = deployment.capabilities()
            check = spec.validate_directory if directory else spec.validate_item
            check(item, self.database.config, capabilities=capabilities.get(platform))

        for item in prepared["expanded"]:
            validate(item)
        for dir_item in prepared.get("expanded_directories", []):
            validate(dir_item, True)
        return prepared

    @staticmethod
    def public_manifest(manifest):
        public = json.loads(canonical(manifest))
        for unit in public["upload_units"]:
            for target in unit["targets"]:
                target.pop("account_id", None)
                target.pop("expected_mid", None)
                target.pop("expected_uid", None)
                target.pop("engine_build_id", None)
        return public

    def _frozen_manifest(self, prepared):
        if "full_manifest" in prepared:
            return prepared["full_manifest"]
        if "_public" not in prepared:
            prepared["_public"] = self.public_manifest(prepared["manifest"])
        return prepared["_public"]

    def save_work(self, conn, prepared, *, preserve_file_registration=False, save_details=True):
        at, manifest = self.clock(), prepared["manifest"]
        work_id = manifest["work"]["id"]
        root = db.one(conn, select(db.roots).where(db.roots.c.directory == prepared["directory"]))
        if root is None:
            root = {"id": uid(), "directory": prepared["directory"]}
            conn.execute(insert(db.roots).values(**root))
        existing = db.one(conn, select(db.works).where(db.works.c.id == work_id))
        if "registered_root_id" in prepared:
            if (
                not existing
                or prepared["registered_root_id"] != root["id"]
                or existing["root_id"] != root["id"]
                or existing["manifest_path"] != prepared["manifest_path"]
            ):
                raise Problem("version_conflict", "作品登记位置已变化，请重新预览", 409)
            prepared["source"] = existing["source"]
        # Internal account IDs belong to the snapshot, not the public manifest.
        public = self._frozen_manifest(prepared)
        metadata = ("manifest_path", "config_version", "source")
        if (
            existing
            and not preserve_file_registration
            and prepared.get("config_version") is None
            and existing["root_id"] == root["id"]
            and existing["manifest"] == public
        ):
            prepared.update({field: existing[field] for field in metadata})
        values = {
            "root_id": root["id"],
            "manifest": public,
            "updated_at": at,
            **{field: prepared.get(field) for field in metadata},
        }
        # An independent inline description can create a task without replacing its file registration.
        keep_registration = "full_manifest" in prepared or (
            preserve_file_registration
            and existing is not None
            and existing["manifest_path"] is not None
            and prepared.get("config_version") is None
        )
        if existing is None:
            conn.execute(insert(db.works).values(id=work_id, created_at=at, **values))
        elif not keep_registration:
            conn.execute(update(db.works).where(db.works.c.id == work_id).values(**values))
        account_ids = [
            target["account_id"] for unit in manifest["upload_units"] for target in unit["targets"]
        ]
        accounts_by_id = {
            a["id"]: a for a in db.many_in(conn, select(db.accounts), db.accounts.c.id, account_ids)
        }
        for unit in manifest["upload_units"]:
            for target in unit["targets"]:
                account = accounts_by_id.get(target["account_id"])
                if account is None:
                    raise Problem("not_found", "资源不存在", 404)
                spec = get_platform(target["platform"])
                id_changed = not spec.check_account_unchanged(account, target)
                unavailable = not account["enabled"]
                if id_changed or (target["enabled"] and unavailable):
                    raise Problem("invalid_account", "目标账号已停用", 409)
        if not keep_registration:
            db.add_event(
                conn,
                work_id,
                "work.registered",
                {"root_id": root["id"]},
                at=at,
                sequence=1 if existing is None else None,
            )
        if not save_details:
            return {"root_id": root["id"]}
        unit_ids, target_ids = {}, {}
        for unit in manifest["upload_units"]:
            unit_ids[unit["id"]] = unit_id = uid()
            conn.execute(
                insert(db.units).values(
                    id=unit_id,
                    work_id=work_id,
                    logical_id=unit["id"],
                    mode=unit["mode"],
                    snapshot=unit,
                )
            )
            for target in unit["targets"]:
                target_id = uid()
                if target["enabled"]:
                    target_ids[(unit["id"], target["platform"], target["account_id"])] = target_id
                conn.execute(
                    insert(db.targets).values(
                        id=target_id,
                        unit_id=unit_id,
                        account_id=target["account_id"],
                        platform=target["platform"],
                        enabled=target["enabled"],
                        options=target["options"],
                    )
                )
        return {
            "root_id": root["id"],
            "unit_ids": unit_ids,
            "target_ids": target_ids,
        }

    @staticmethod
    def identity(work_id, item):
        return {
            "work_id": work_id,
            "unit_logical_id": item["unit_id"],
            "mode": item["mode"],
            "item_key": item["item_key"],
            "platform": item["target"]["platform"],
            "account_id": item["target"]["account_id"],
        }

    def ledger(self, conn, identity):
        return db.one(
            conn, select(db.ledgers).where(*[db.ledgers.c[k] == v for k, v in identity.items()])
        )

    @staticmethod
    def directory_identity(work_id, item):
        return {
            "work_id": work_id,
            "unit_logical_id": item["unit_id"],
            "directory_logical_id": item["directory_logical_id"],
            "platform": item["target"]["platform"],
            "account_id": item["target"]["account_id"],
        }

    def directory_ledger(self, conn, identity):
        return db.one(
            conn,
            select(db.directory_ledgers).where(
                *[db.directory_ledgers.c[k] == v for k, v in identity.items()]
            ),
        )

    @staticmethod
    def _batch_ledgers(conn, table, identities, member):
        # Manifest validation makes each enabled unit/target/member unique. Read once
        # under the write lock and keep misses in their original manifest positions.
        groups = {}
        for index, identity in enumerate(identities):
            scope = tuple((k, v) for k, v in identity.items() if k != member)
            groups.setdefault(scope, {})[identity[member]] = index
        rows = [None] * len(identities)
        for scope, positions in groups.items():
            query = select(table).filter_by(**dict(scope))
            keys = list(positions)
            # Leave room for the fixed identity columns on SQLite builds limited to 999.
            for start in range(0, len(keys), 900):
                page = query.where(table.c[member].in_(keys[start : start + 900]))
                for row in db.many(conn, page):
                    rows[positions[row[member]]] = row
        return rows

    def _record_engine_operation(
        self,
        conn,
        *,
        platform: str,
        owner_kind: str,
        owner_id: str,
        submission_round: int,
        account_id: str,
        remote_user_id: str,
        frozen_input: dict,
        engine_build_id: str | None,
        at: float,
    ) -> str:
        op_id = uid()
        conn.execute(
            insert(db.engine_operations),
            dict(
                id=op_id,
                platform=platform,
                owner_kind=owner_kind,
                task_id=owner_id if owner_kind == "task" else None,
                directory_operation_id=owner_id if owner_kind == "directory_operation" else None,
                submission_round=submission_round,
                account_id=account_id,
                remote_user_id=remote_user_id,
                input_digest=_input_digest(frozen_input),
                frozen_input=frozen_input,
                engine_build_id=engine_build_id,
                created_at=at,
                updated_at=at,
            ),
        )
        return op_id

    def _snapshot(self, item, prepared, saved, batch_id):
        snapshot = {**item, "root_id": saved["root_id"], "directory": prepared["directory"]}
        if prepared.get("config_version"):
            snapshot.update(
                manifest_path=prepared["manifest_path"],
                config_version=prepared["config_version"],
                source=prepared.get("source"),
            )
            if batch_id:
                snapshot["manifest_batch_id"] = batch_id
            else:
                snapshot["manifest"] = self._frozen_manifest(prepared)
        return snapshot

    @staticmethod
    def strip_manifests(rows):
        """列表、概览与批次成员响应去掉重复展开的整份 manifest 及内部 manifest_batch_id 引用。"""
        for row in rows:
            snap = row.get("snapshot")
            if isinstance(snap, dict) and ("manifest" in snap or "manifest_batch_id" in snap):
                cleaned = snap.copy()
                cleaned.pop("manifest", None)
                cleaned.pop("manifest_batch_id", None)
                row["snapshot"] = cleaned

    @staticmethod
    def restore_manifests(conn, rows):
        """仅用于单条详情与旧版完整响应按原创建批次还原 manifest，引用批次绝非所有者。"""
        refs = {}
        for row in rows:
            snap = row["snapshot"]
            owner = snap.get("manifest_batch_id")
            if owner:
                refs.setdefault(owner, []).append(row)
        if not refs:
            return
        b = db.submission_batches.c
        m = db.batch_members.c
        owners = {
            r["id"]: r for r in db.many_in(conn, select(db.submission_batches), b.id, refs.keys())
        }
        membership = set()
        member_id = func.coalesce(m.task_id, m.directory_operation_id)
        for b_part in db.chunks(refs.keys(), 450):
            b_identifiers = list(
                dict.fromkeys(r.get("id") or r["task_id"] for owner in b_part for r in refs[owner])
            )
            for id_part in db.chunks(b_identifiers, 450):
                membership.update(
                    conn.execute(
                        select(m.batch_id, member_id).where(
                            m.batch_id.in_(b_part),
                            m.ownership == "owned",
                            member_id.in_(id_part),
                        )
                    )
                )
        for bid, group in refs.items():
            batch = owners.get(bid)
            for row in group:
                identifier = row.get("id") or row["task_id"]
                snapshot = row["snapshot"].copy()
                del snapshot["manifest_batch_id"]
                if (
                    not batch
                    or (bid, identifier) not in membership
                    or batch["config_version"] != snapshot.get("config_version")
                    or batch["root_id"] != snapshot.get("root_id")
                    or batch["work_id"] != row.get("work_id", batch["work_id"])
                ):
                    snapshot["manifest_error"] = {"member_id": identifier, "batch_id": bid}
                else:
                    frozen = batch["manifest_snapshot"]
                    snapshot["manifest"] = frozen.get("manifest", frozen)
                row["snapshot"] = snapshot

    def create_directory_operation(
        self,
        conn,
        item,
        ledger,
        prepared,
        saved,
        execution,
        *,
        parent_operation_id=None,
        parent_status=None,
        previous=None,
        batch_id=None,
    ):
        at, op_id = self.clock(), uid()
        planned = (
            timestamp(execution.scheduled_at) if execution.execution_type == "scheduled" else at
        )
        initial_status, blocked_reason = _dependency_initial_state(parent_status)
        snapshot = self._snapshot(item, prepared, saved, batch_id)
        account_id = item["target"]["account_id"]
        submission_round = ledger["round"] + 1
        values = dict(
            id=op_id,
            work_id=ledger["work_id"],
            unit_id=saved["unit_ids"][item["unit_id"]],
            target_id=saved["target_ids"][
                (item["unit_id"], item["target"]["platform"], account_id)
            ],
            ledger_id=ledger["id"],
            account_id=account_id,
            parent_operation_id=parent_operation_id,
            previous_operation_id=previous,
            submission_round=submission_round,
            logical_id=item["directory_logical_id"],
            remote_path=item["remote_path"],
            status=initial_status,
            result_source=None,
            remote_fs_id=None,
            blocked_reason=blocked_reason,
            version=1,
            snapshot=snapshot,
            execution_type=execution.execution_type,
            scheduled_at=planned,
            max_lateness_seconds=execution.max_lateness_seconds,
            retry_policy=execution.retry_policy.model_dump(),
            attempt_count=0,
            next_attempt_at=planned,
            fence=0,
            created_at=at,
            updated_at=at,
            completed_at=at if initial_status in TERMINAL else None,
        )
        conn.execute(insert(db.directory_operations).values(**values))
        conn.execute(
            update(db.directory_ledgers)
            .where(db.directory_ledgers.c.id == ledger["id"])
            .values(current_operation_id=op_id, round=submission_round)
        )
        remote_user_id = item["target"].get("expected_uid") or ""
        frozen_input = {
            "owner_kind": "directory_operation",
            "directory_operation_id": op_id,
            "submission_round": submission_round,
            "platform": item["target"]["platform"],
            "account_id": account_id,
            "owner_uid": remote_user_id,
            "remote_path": item["remote_path"],
            "conflict_policy": item["target"]["options"]["conflict_policy"],
        }
        if (
            item["target"]["platform"] == "gdrive"
            and parent_operation_id is None
            and item["target"]["options"].get("remote_directory_id")
        ):
            frozen_input["remote_directory_id"] = item["target"]["options"]["remote_directory_id"]
        engine_op_id = self._record_engine_operation(
            conn,
            platform=item["target"]["platform"],
            owner_kind="directory_operation",
            owner_id=op_id,
            submission_round=submission_round,
            account_id=account_id,
            remote_user_id=remote_user_id,
            frozen_input=frozen_input,
            engine_build_id=item["target"].get("engine_build_id"),
            at=at,
        )
        db.add_event(
            conn,
            op_id,
            "directory_operation." + initial_status.lower(),
            {
                "submission_round": submission_round,
                "parent_operation_id": parent_operation_id,
                "blocked_reason": blocked_reason,
                "engine_operation_id": engine_op_id,
            },
            directory_operation_id=op_id,
            at=at,
            sequence=1,
        )
        return {
            "directory_operation_id": op_id,
            "logical_id": item["directory_logical_id"],
            "remote_path": item["remote_path"],
            "parent_operation_id": parent_operation_id,
            "submission_round": submission_round,
            "created": True,
            "status": initial_status,
            "engine_operation_id": engine_op_id,
        }

    def create_task(
        self,
        conn,
        item,
        ledger,
        prepared,
        saved,
        execution,
        previous=None,
        *,
        parent_directory_operation_id=None,
        parent_directory_status=None,
        batch_id=None,
    ):
        at, task_id = self.clock(), uid()
        planned = (
            timestamp(execution.scheduled_at) if execution.execution_type == "scheduled" else at
        )
        initial_status, blocked_reason = _dependency_initial_state(parent_directory_status)
        snapshot = self._snapshot(item, prepared, saved, batch_id)
        snapshot["assets"] = [
            {**ref, "relative_path": prepared["assets"][ref["asset_id"]]["relative_path"]}
            for ref in item["assets"]
        ]
        if blocked_reason:
            snapshot["blocked_reason"] = blocked_reason
        account_id = item["target"]["account_id"]
        values = dict(
            id=task_id,
            work_id=ledger["work_id"],
            unit_id=saved["unit_ids"][item["unit_id"]],
            target_id=saved["target_ids"][
                (item["unit_id"], item["target"]["platform"], account_id)
            ],
            ledger_id=ledger["id"],
            account_id=account_id,
            previous_task_id=previous,
            parent_directory_operation_id=parent_directory_operation_id,
            submission_round=ledger["round"] + 1,
            status=initial_status,
            version=1,
            snapshot=snapshot,
            execution_type=execution.execution_type,
            scheduled_at=planned,
            max_lateness_seconds=execution.max_lateness_seconds,
            retry_policy=execution.retry_policy.model_dump(),
            attempt_count=0,
            next_attempt_at=planned,
            fence=0,
            created_at=at,
            updated_at=at,
            completed_at=at if initial_status in TERMINAL else None,
        )
        conn.execute(insert(db.tasks), values)
        conn.execute(
            update(db.ledgers).where(db.ledgers.c.id == ledger["id"]),
            {"current_task_id": task_id, "round": values["submission_round"]},
        )
        target_platform = item["target"]["platform"]
        if target_platform in ("baidu", "gdrive"):
            remote_user_id = item["target"].get("expected_uid") or ""
            asset_rel = snapshot["assets"][0]["relative_path"]
            frozen_input = {
                "owner_kind": "task",
                "task_id": task_id,
                "submission_round": values["submission_round"],
                "platform": target_platform,
                "account_id": account_id,
                "owner_uid": remote_user_id,
                "directory": prepared["directory"],
                "local_relative_path": asset_rel,
                "remote_path": item["remote_path"],
                "conflict_policy": item["target"]["options"]["conflict_policy"],
            }
            self._record_engine_operation(
                conn,
                platform=target_platform,
                owner_kind="task",
                owner_id=task_id,
                submission_round=values["submission_round"],
                account_id=account_id,
                remote_user_id=remote_user_id,
                frozen_input=frozen_input,
                engine_build_id=item["target"].get("engine_build_id"),
                at=at,
            )
        db.add_event(
            conn,
            task_id,
            "task." + initial_status.lower(),
            {
                "submission_round": values["submission_round"],
                "previous_task_id": previous,
                **(
                    {"parent_directory_operation_id": parent_directory_operation_id}
                    if parent_directory_operation_id
                    else {}
                ),
                **({"blocked_reason": blocked_reason} if blocked_reason else {}),
            },
            task_id=task_id,
            at=at,
            sequence=1,
        )
        self.fault("after_task")
        return {
            "task_id": task_id,
            "submission_round": values["submission_round"],
            "created": True,
            "status": initial_status,
            "snapshot": snapshot,
            "previous_task_id": previous,
        }

    def _find_reusable_batch(
        self,
        conn,
        work_id,
        root_id,
        config_version,
        public_manifest,
        execution_type,
        expected_members,
    ):
        # Sort only candidate IDs. A one-member retry cannot match a longer
        # batch, and older versions need never enter the JSON decoder.
        b, m = db.submission_batches.c, db.batch_members.c
        last_kind, last_id = expected_members[-1]
        member = m.task_id if last_kind == "task" else m.directory_operation_id
        candidates = conn.scalars(
            select(b.id)
            .where(
                b.work_id == work_id,
                b.root_id == root_id,
                b.execution_type == execution_type,
                b.config_version == config_version,
                select(m.id)
                .where(
                    m.batch_id == b.id, m.position == len(expected_members) - 1, member == last_id
                )
                .exists(),
            )
            .order_by(b.created_at.desc(), literal_column("submission_batches.rowid").desc())
        )
        for identifier in candidates:
            batch = db.get(conn, db.submission_batches, identifier)
            if batch["manifest_snapshot"] != public_manifest:
                continue
            members = db.many(
                conn,
                select(db.batch_members)
                .where(db.batch_members.c.batch_id == batch["id"])
                .order_by(db.batch_members.c.position),
            )
            actual = [
                (
                    m["member_kind"],
                    m["task_id"] if m["member_kind"] == "task" else m["directory_operation_id"],
                )
                for m in members
            ]
            if actual == expected_members:
                return batch, members
        return None, None

    @staticmethod
    def _directory_target_matches_operation(
        operation: dict, expected_remote_path: str, target_dict: dict
    ) -> bool:
        if (
            operation["remote_path"] != expected_remote_path
            or operation["snapshot"]["target"]["expected_uid"] != target_dict["expected_uid"]
        ):
            return False
        if target_dict["platform"] == "gdrive":
            if operation["logical_id"] == RESERVED_DIRECTORY_LOGICAL_ID:
                old_dir_id = operation["snapshot"]["target"]["options"].get("remote_directory_id")
                new_dir_id = target_dict["options"].get("remote_directory_id")
                if old_dir_id != new_dir_id:
                    return False
            if operation["status"] == "SUCCEEDED":
                raw_fid = (operation.get("remote_fs_id") or "").strip()
                if (
                    not raw_fid
                    or raw_fid == "root"
                    or not GDRIVE_REMOTE_FS_ID_PATTERN.fullmatch(raw_fid)
                ):
                    return False
        return True

    def _matching_parent(self, conn, prepared, item):
        parent_id = item.get("parent_directory_logical_id")
        if not parent_id:
            return None
        work_id = prepared["manifest"]["work"]["id"]
        expected = {d["directory_logical_id"]: d for d in prepared["expanded_directories"]}
        direct = None
        child = None
        while parent_id:
            parent = expected[parent_id]
            ledger = self.directory_ledger(conn, self.directory_identity(work_id, parent))
            if not ledger or not ledger["current_operation_id"]:
                raise Problem(
                    "parent_directory_missing", f"请先提交父目录 {parent['remote_path']}", 409
                )
            operation = db.get(conn, db.directory_operations, ledger["current_operation_id"])
            if not self._directory_target_matches_operation(
                operation, parent["remote_path"], item["target"]
            ) or (child and child["parent_operation_id"] != operation["id"]):
                raise Problem(
                    "parent_directory_changed",
                    f"父目录已变化，请重新预览并核对 {parent['remote_path']}",
                    409,
                )
            direct = direct or operation
            child = operation
            parent_id = parent["parent_directory_logical_id"]
        if child["parent_operation_id"] is not None:
            raise Problem("parent_directory_changed", "目标根目录已变化，请重新预览", 409)
        return direct

    def submit_prepared(
        self, conn, prepared, execution, *, previous=None, from_schedule=False, compact=False
    ):
        expanded_dirs = prepared.get("expanded_directories", [])
        if not prepared["expanded"] and not expanded_dirs:
            raise Problem("no_targets", "没有启用的上传目标")
        manifest = prepared["manifest"]
        work_id = manifest["work"]["id"]
        has_file_set = any(unit["mode"] == "file_set" for unit in manifest["upload_units"])
        has_video = any(unit["mode"] != "file_set" for unit in manifest["upload_units"])
        items = prepared["expanded"]
        old = None
        if previous:
            old = db.get(conn, db.tasks, previous)
            ledger = db.get(conn, db.ledgers, old["ledger_id"])
            if old["status"] not in DEFINITE or ledger["current_task_id"] != previous:
                raise Problem(
                    "resubmit_conflict",
                    "只可重新提交结果明确的当前任务",
                    409,
                    {"current_task_id": ledger["current_task_id"]},
                )
            items = [
                item
                for item in items
                if all(ledger[k] == v for k, v in self.identity(work_id, item).items())
            ]
            if len(items) != 1:
                raise Problem("submission_removed", "原投稿的单元、模式、视频或目标已经移除或改变")
            expanded_dirs = []

        # 对于新增的 file_set / 混合批次：必须同时比对 work_id、root_id、config_version、manifest_snapshot 与完整冻结成员列表
        public_manifest = self._frozen_manifest(prepared) if has_file_set else None
        reusable_batch, reusable_members = None, None
        identities = [self.identity(work_id, item) for item in items]
        dir_identities = [self.directory_identity(work_id, item) for item in expanded_dirs]
        dir_ledgers = self._batch_ledgers(
            conn, db.directory_ledgers, dir_identities, "directory_logical_id"
        )
        if has_file_set and not previous:
            ledgers = self._batch_ledgers(conn, db.ledgers, identities, "item_key")
            existing_root = db.one(
                conn, select(db.roots).where(db.roots.c.directory == prepared["directory"])
            )
            effective_config_version = prepared.get("config_version")
            if effective_config_version is None and existing_root is not None:
                existing_work = db.one(conn, select(db.works).where(db.works.c.id == work_id))
                if (
                    existing_work
                    and existing_work["root_id"] == existing_root["id"]
                    and existing_work["manifest"] == public_manifest
                ):
                    effective_config_version = existing_work["config_version"]
            if (
                existing_root is not None
                and all(row and row["current_operation_id"] for row in dir_ledgers)
                and all(row and row["current_task_id"] for row in ledgers)
            ):
                expected_members = [
                    ("directory_operation", row["current_operation_id"]) for row in dir_ledgers
                ] + [("task", row["current_task_id"]) for row in ledgers]
                reusable_batch, reusable_members = self._find_reusable_batch(
                    conn,
                    work_id,
                    existing_root["id"],
                    effective_config_version,
                    public_manifest,
                    execution.execution_type,
                    expected_members,
                )
        else:
            ledgers = [self.ledger(conn, identity) for identity in identities]
        existing_dir_ids = [
            d_ledger["current_operation_id"]
            for d_ledger in dir_ledgers
            if d_ledger and d_ledger["current_operation_id"]
        ]
        existing_dirs = (
            {
                row["id"]: row
                for row in db.many_in(
                    conn,
                    select(db.directory_operations),
                    db.directory_operations.c.id,
                    existing_dir_ids,
                )
            }
            if existing_dir_ids
            else {}
        )
        need_task_rows = (has_file_set and not previous and reusable_batch is None) or (
            not previous and not compact
        )
        existing_task_ids = (
            [
                t_ledger["current_task_id"]
                for t_ledger in ledgers
                if t_ledger and t_ledger["current_task_id"]
            ]
            if need_task_rows
            else []
        )
        existing_tasks = (
            {
                row["id"]: row
                for row in db.many_in(conn, select(db.tasks), db.tasks.c.id, existing_task_ids)
            }
            if existing_task_ids
            else {}
        )
        if has_file_set and not previous and reusable_batch is None:
            # 受理前先整体检查是否需要复用仍在途或待核验的旧项（零半批次！）
            blocked_dirs = [
                op_id
                for op_id in existing_dir_ids
                if existing_dirs[op_id]["status"] not in DEFINITE
            ]
            blocked_tasks = [
                tid for tid in existing_task_ids if existing_tasks[tid]["status"] not in DEFINITE
            ]
            if blocked_dirs or blocked_tasks:
                raise Problem(
                    "batch_reuse_inflight_blocked",
                    "新批次不能复用仍在途或待核验的任务或目录操作",
                    409,
                    {
                        "blocked_task_ids": blocked_tasks,
                        "blocked_directory_operation_ids": blocked_dirs,
                    },
                )

        is_batch_submission = has_file_set and (not previous or items[0]["mode"] == "file_set")
        batch_id = uid() if is_batch_submission and reusable_batch is None else None
        saved = None
        dir_response = []
        dir_lookup: dict[tuple[str, str, str, str], dict] = {}
        batch_member_rows: list[tuple[str, str, str]] = []

        for dir_item, d_identity, d_ledger in zip(expanded_dirs, dir_identities, dir_ledgers):
            parent_key = (
                (
                    dir_item["unit_id"],
                    dir_item["parent_directory_logical_id"],
                    dir_item["target"]["platform"],
                    dir_item["target"]["account_id"],
                )
                if dir_item["parent_directory_logical_id"]
                else None
            )
            parent_op = dir_lookup.get(parent_key) if parent_key else None
            key = (
                dir_item["unit_id"],
                dir_item["directory_logical_id"],
                dir_item["target"]["platform"],
                dir_item["target"]["account_id"],
            )
            if d_ledger and d_ledger["current_operation_id"]:
                op = existing_dirs[d_ledger["current_operation_id"]]
                expected_parent_id = parent_op["id"] if parent_op else None
                if (
                    not self._directory_target_matches_operation(
                        op, dir_item["remote_path"], dir_item["target"]
                    )
                    or op["parent_operation_id"] != expected_parent_id
                ):
                    raise Problem(
                        "parent_directory_changed",
                        f"父目录目标或远端目录 ID 已变化，请重新预览或重提父目录 {dir_item['remote_path']}",
                        409,
                    )
                dir_lookup[key] = op
                dir_response.append(
                    {
                        "directory_operation_id": op["id"],
                        "logical_id": op["logical_id"],
                        "remote_path": op["remote_path"],
                        "parent_operation_id": op["parent_operation_id"],
                        "submission_round": op["submission_round"],
                        "created": False,
                        "status": op["status"],
                    }
                )
                batch_member_rows.append(("directory_operation", op["id"], "referenced_terminal"))
                continue
            if saved is None:
                saved = self.save_work(conn, prepared, preserve_file_registration=not from_schedule)
            if d_ledger is None:
                d_ledger = {"id": uid(), **d_identity, "round": 0}
                conn.execute(insert(db.directory_ledgers).values(**d_ledger))
            created_dir = self.create_directory_operation(
                conn,
                dir_item,
                d_ledger,
                prepared,
                saved,
                execution,
                parent_operation_id=parent_op["id"] if parent_op else None,
                parent_status=parent_op["status"] if parent_op else None,
                batch_id=batch_id,
            )
            dir_lookup[key] = {
                "id": created_dir["directory_operation_id"],
                "status": created_dir["status"],
            }
            dir_response.append(created_dir)
            batch_member_rows.append(
                ("directory_operation", created_dir["directory_operation_id"], "owned")
            )

        response = []
        for item, identity, ledger in zip(items, identities, ledgers):
            if ledger and not previous:
                task_id = ledger["current_task_id"]
                if compact:
                    response.append({"task_id": task_id, "created": False})
                    batch_member_rows.append(("task", task_id, "referenced_terminal"))
                    continue
                task = existing_tasks[task_id]
                response.append(
                    {
                        "task_id": task["id"],
                        "submission_round": task["submission_round"],
                        "created": False,
                        "status": task["status"],
                        "snapshot": task["snapshot"],
                        "previous_task_id": task["previous_task_id"],
                    }
                )
                batch_member_rows.append(("task", task["id"], "referenced_terminal"))
                continue
            if saved is None:
                saved = self.save_work(conn, prepared, preserve_file_registration=not from_schedule)
            if ledger is None:
                ledger = {"id": uid(), **identity, "round": 0}
                conn.execute(insert(db.ledgers), ledger)
            parent_dir_op = None
            if item.get("parent_directory_logical_id"):
                parent_key = (
                    item["unit_id"],
                    item["parent_directory_logical_id"],
                    item["target"]["platform"],
                    item["target"]["account_id"],
                )
                parent_dir_op = dir_lookup.get(parent_key)
                if parent_dir_op is None and previous:
                    parent_dir_op = self._matching_parent(conn, prepared, item)
            created_task = self.create_task(
                conn,
                item,
                ledger,
                prepared,
                saved,
                execution,
                previous,
                parent_directory_operation_id=parent_dir_op["id"] if parent_dir_op else None,
                parent_directory_status=parent_dir_op["status"] if parent_dir_op else None,
                batch_id=batch_id,
            )
            response.append(
                {"task_id": created_task["task_id"], "created": True} if compact else created_task
            )
            batch_member_rows.append(("task", created_task["task_id"], "owned"))

        if saved is None:
            saved = self.save_work(
                conn,
                prepared,
                preserve_file_registration=not from_schedule,
                save_details=not (from_schedule or has_file_set),
            )

        if not compact and not from_schedule:
            # Existing members may belong to a different immutable batch.
            self.restore_manifests(conn, [r for r in response if not r["created"]])
            for row in response:
                if row["created"] and "manifest_batch_id" in row["snapshot"]:
                    row["snapshot"].pop("manifest_batch_id")
                    row["snapshot"]["manifest"] = public_manifest
        if not is_batch_submission:
            return {"work_id": work_id, "tasks": response}

        # 同清单普通重放：直接复用既有不可变批次（沿用该批次的原始 owned / referenced_terminal 归属）
        if (
            reusable_batch is not None
            and reusable_members is not None
            and all(not item["created"] for item in response)
            and all(not d["created"] for d in dir_response)
        ):
            return {
                "work_id": work_id,
                "batch_id": reusable_batch["id"],
                "tasks": response,
                "directory_operations": dir_response,
                "owned_task_ids": [
                    m["task_id"]
                    for m in reusable_members
                    if m["member_kind"] == "task" and m["ownership"] == "owned"
                ],
                "referenced_task_ids": [
                    m["task_id"]
                    for m in reusable_members
                    if m["member_kind"] == "task" and m["ownership"] == "referenced_terminal"
                ],
                "owned_directory_operation_ids": [
                    m["directory_operation_id"]
                    for m in reusable_members
                    if m["member_kind"] == "directory_operation" and m["ownership"] == "owned"
                ],
                "referenced_directory_operation_ids": [
                    m["directory_operation_id"]
                    for m in reusable_members
                    if m["member_kind"] == "directory_operation"
                    and m["ownership"] == "referenced_terminal"
                ],
            }

        # 冻结新不可变批次及成员归属（owned / referenced_terminal）；单任务重提显式标记，不与普通整单批次混淆
        batch_kind = "mixed" if (has_video and not previous) else "file_set"
        batch_snapshot = (
            {"resubmit_of_task": previous, "manifest": public_manifest}
            if previous
            else public_manifest
        )
        conn.execute(
            insert(db.submission_batches).values(
                id=batch_id,
                work_id=work_id,
                root_id=saved["root_id"],
                config_version=prepared.get("config_version"),
                manifest_snapshot=batch_snapshot,
                source=prepared.get("source"),
                kind=batch_kind,
                execution_type=execution.execution_type,
                created_at=self.clock(),
            )
        )
        conn.execute(
            insert(db.batch_members),
            [
                dict(
                    id=uid(),
                    batch_id=batch_id,
                    member_kind=member_kind,
                    task_id=member_id if member_kind == "task" else None,
                    directory_operation_id=(
                        member_id if member_kind == "directory_operation" else None
                    ),
                    ownership=ownership,
                    position=position,
                )
                for position, (member_kind, member_id, ownership) in enumerate(batch_member_rows)
            ],
        )
        return {
            "work_id": work_id,
            "batch_id": batch_id,
            "tasks": response,
            "directory_operations": dir_response,
            "owned_task_ids": [
                mid for kind, mid, own in batch_member_rows if kind == "task" and own == "owned"
            ],
            "referenced_task_ids": [
                mid
                for kind, mid, own in batch_member_rows
                if kind == "task" and own == "referenced_terminal"
            ],
            "owned_directory_operation_ids": [
                mid
                for kind, mid, own in batch_member_rows
                if kind == "directory_operation" and own == "owned"
            ],
            "referenced_directory_operation_ids": [
                mid
                for kind, mid, own in batch_member_rows
                if kind == "directory_operation" and own == "referenced_terminal"
            ],
        }

    def registration(self, key, request: Registration):
        def action(conn, prepared):
            saved = self.save_work(conn, prepared)
            return {"work_id": prepared["manifest"]["work"]["id"], "root_id": saved["root_id"]}

        return self.mutate(
            "POST:/works",
            key,
            request,
            lambda: self.prepare_work(request.directory, request.manifest),
            action,
            201,
        )

    @staticmethod
    def matching_inline_source(paths, inline, *, max_bytes=None):
        # An inline caller can supply its own description even when the registered file is gone.
        try:
            contents = read_submission_manifest(paths, max_bytes=max_bytes)
            if Manifest.model_validate(contents[0]).normalized() == inline.normalized():
                return contents
        except (Problem, ValueError, OSError):
            pass
        return None

    def current_description(self, work_id, request=None, *, previous=None, directory_op=False):
        selection = None
        with self.database.read() as conn:
            work = db.get(conn, db.works, work_id)
            root = db.get(conn, db.roots, work["root_id"])
            if previous:
                old = db.get(conn, db.directory_operations if directory_op else db.tasks, previous)
                if directory_op or old["snapshot"]["mode"] == "file_set":
                    ledger = db.get(
                        conn, db.directory_ledgers if directory_op else db.ledgers, old["ledger_id"]
                    )
                    account = db.get(conn, db.accounts, ledger["account_id"])
                    if old["snapshot"]["target"]["expected_uid"] != account["remote_user_id"]:
                        raise Problem("account_identity_changed", "目标账号 UID 已变化", 409)
                    selection = {**ledger, "reference": account["reference"]}
        directory = (
            request.directory if request and request.directory is not None else root["directory"]
        )
        inline = request.manifest if request else None
        expected = request.expected_version if request else None
        if expected is not None and (
            request.manifest_path != work["manifest_path"]
            or request.asset_root != lexical_root(root["directory"])
        ):
            raise Problem("version_conflict", "作品登记位置已变化，请重新预览", 409)
        contents = None
        max_bytes = self.database.config.max_manifest_bytes
        if work["manifest_path"] and lexical_root(directory) == lexical_root(root["directory"]):
            paths = SubmissionPaths(manifest_path=work["manifest_path"], asset_root=directory)
            contents = (
                read_submission_manifest(paths, expected, max_bytes=max_bytes)
                if inline is None
                else self.matching_inline_source(paths, inline, max_bytes=max_bytes)
            )
        if contents is not None:
            manifest, directory, revision = contents
            prepared = self.prepare_work(
                directory,
                manifest,
                fixed_root=True,
                selection=selection,
                raw_asset_root=paths.asset_root,
            )
            prepared.update(
                manifest_path=work["manifest_path"], config_version=revision, source=work["source"]
            )
            if request is not None:
                prepared["registered_root_id"] = work["root_id"]
        else:
            prepared = self.prepare_work(
                directory,
                inline if inline is not None else read_manifest(directory, max_bytes=max_bytes),
                selection=selection,
            )
        if prepared["manifest"]["work"]["id"] != work_id:
            raise Problem("work_id_mismatch", "manifest.work.id 必须与 URL 作品编号一致")
        return prepared

    def preview(self, work_id):
        prepared = self.current_description(work_id)
        fields = ("work_id", "unit_logical_id", "mode", "item_key", "platform", "account_id")
        dir_fields = (
            "work_id",
            "unit_logical_id",
            "directory_logical_id",
            "platform",
            "account_id",
        )
        with self.database.read() as conn:
            prior = db.many(conn, select(db.ledgers).where(db.ledgers.c.work_id == work_id))
            prior_by_key = {tuple(ledger[k] for k in fields): ledger for ledger in prior}
            matched_task_ids = []
            identities = set()
            item_matches = []
            for item in prepared["expanded"]:
                identity = self.identity(work_id, item)
                key = tuple(identity[k] for k in fields)
                identities.add(key)
                ledger = prior_by_key.get(key)
                if ledger and ledger["current_task_id"]:
                    matched_task_ids.append(ledger["current_task_id"])
                item_matches.append((item, identity, ledger))
            tasks_by_id = (
                {
                    row["id"]: row
                    for row in db.many_in(conn, select(db.tasks), db.tasks.c.id, matched_task_ids)
                }
                if matched_task_ids
                else {}
            )
            for item, identity, ledger in item_matches:
                item["existing_task"] = (
                    tasks_by_id[ledger["current_task_id"]]
                    if ledger and ledger["current_task_id"] in tasks_by_id
                    else None
                )
                item["submission_identity"] = identity
                item["submission_action"] = "reuse_current" if ledger else "create_new_submission"
            prepared["previously_submitted_not_in_preview"] = [
                {
                    **{key: ledger[key] for key in fields},
                    "current_task_id": ledger["current_task_id"],
                }
                for ledger in prior
                if tuple(ledger[key] for key in fields) not in identities
            ]

            prior_dirs = db.many(
                conn,
                select(db.directory_ledgers).where(db.directory_ledgers.c.work_id == work_id),
            )
            prior_dirs_by_key = {
                tuple(ledger[k] for k in dir_fields): ledger for ledger in prior_dirs
            }
            matched_dir_ids = []
            dir_identities = set()
            dir_matches = []
            for dir_item in prepared.get("expanded_directories", []):
                d_identity = self.directory_identity(work_id, dir_item)
                d_key = tuple(d_identity[k] for k in dir_fields)
                dir_identities.add(d_key)
                d_ledger = prior_dirs_by_key.get(d_key)
                if d_ledger and d_ledger["current_operation_id"]:
                    matched_dir_ids.append(d_ledger["current_operation_id"])
                dir_matches.append((dir_item, d_identity, d_ledger))
            dirs_by_id = (
                {
                    row["id"]: row
                    for row in db.many_in(
                        conn,
                        select(db.directory_operations),
                        db.directory_operations.c.id,
                        matched_dir_ids,
                    )
                }
                if matched_dir_ids
                else {}
            )
            for dir_item, d_identity, d_ledger in dir_matches:
                dir_item["existing_directory_operation"] = (
                    dirs_by_id[d_ledger["current_operation_id"]]
                    if d_ledger
                    and d_ledger["current_operation_id"]
                    and d_ledger["current_operation_id"] in dirs_by_id
                    else None
                )
                dir_item["directory_identity"] = d_identity
                dir_item["submission_action"] = (
                    "reuse_current" if d_ledger else "create_new_submission"
                )
            if prior_dirs or prepared.get("expanded_directories"):
                prepared["previously_submitted_directories_not_in_preview"] = [
                    {
                        **{key: ledger[key] for key in dir_fields},
                        "current_operation_id": ledger["current_operation_id"],
                    }
                    for ledger in prior_dirs
                    if tuple(ledger[key] for key in dir_fields) not in dir_identities
                ]
            self.restore_manifests(
                conn,
                [item["existing_task"] for item in prepared["expanded"] if item["existing_task"]]
                + [
                    item["existing_directory_operation"]
                    for item in prepared["expanded_directories"]
                    if item["existing_directory_operation"]
                ],
            )
        public = json.loads(canonical(prepared))
        public["manifest"] = self.public_manifest(public["manifest"])
        return public

    def submit(self, work_id, key, request: Submission, previous=None):
        scope = (
            f"POST:/tasks/{{task_id}}/resubmit:{previous}"
            if previous
            else f"POST:/works/{{work_id}}/submit:{work_id}"
        )
        return self.mutate(
            scope,
            key,
            request,
            lambda: self.current_description(work_id, request, previous=previous),
            lambda conn, prepared: self.submit_prepared(conn, prepared, request, previous=previous),
            201,
        )

    @staticmethod
    def cancel_barrier(conn, task, *, attempt=None):
        if (
            task["snapshot"]["target"]["platform"] != "bilibili"
            or task["status"] in TERMINAL
            or not task["current_attempt_id"]
        ):
            return False
        att = (
            attempt
            if attempt is not None
            else db.get(conn, db.attempts, task["current_attempt_id"])
        )
        if att["handed_off_at"] is None:
            return False
        return (
            task["status"] != "RETRY_WAIT"
            or not att["exit_confirmed"]
            or db.one(
                conn,
                select(db.leases).where(
                    db.leases.c.attempt_id == att["id"], db.leases.c.released_at.is_(None)
                ),
            )
            is not None
        )

    def _available_actions_in_conn(self, conn, task, *, attempt=None):
        handed_off = self.cancel_barrier(conn, task, attempt=attempt)
        ledger = db.get(conn, db.ledgers, task["ledger_id"])
        resubmit_reason = None
        if task["status"] not in DEFINITE or ledger["current_task_id"] != task["id"]:
            resubmit_reason = "只可重提结果明确的当前任务"
        cancel_reason = None
        if task["status"] in TERMINAL:
            cancel_reason = "任务已经结束或需要核验"
        elif task["cancel_requested_at"] is not None:
            cancel_reason = "已请求取消"
        elif handed_off:
            cancel_reason = "任务已经交接给 Bilibili 引擎"
        return {
            name: {"allowed": reason is None, "reason": reason}
            for name, reason in {
                "cancel": cancel_reason,
                "resubmit": resubmit_reason,
                "resolve": None if task["status"] == "UNCERTAIN" else "任务无需人工核验",
            }.items()
        }

    def available_actions(self, task):
        with self.database.read() as conn:
            return self._available_actions_in_conn(conn, task, attempt=task.get("attempt"))

    def _cancel_task_in_tx(self, conn, task_id, at, *, allow_barrier_skip=False, task=None):
        task = task if task is not None else db.get(conn, db.tasks, task_id)
        if task["status"] in TERMINAL:
            return task, False
        if self.cancel_barrier(conn, task):
            if allow_barrier_skip:
                return task, False
            raise Problem(
                "cancellation_not_supported_after_handoff",
                "任务已交接给 Bilibili 引擎，首版不支持取消该次执行",
                409,
            )
        acted = False
        if task["status"] in ("WAITING_DEPENDENCY", "QUEUED", "RETRY_WAIT"):
            task = task_state(conn, task, "CANCELLED", at, cancel_requested_at=at)
            acted = True
        elif task["cancel_requested_at"] is None:
            conn.execute(
                update(db.tasks)
                .where(db.tasks.c.id == task_id)
                .values(cancel_requested_at=at, updated_at=at, version=task["version"] + 1)
            )
            db.add_event(
                conn,
                task_id,
                "task.cancel_requested",
                task_id=task_id,
                attempt_id=task["current_attempt_id"],
                at=at,
            )
            task = {
                **task,
                "cancel_requested_at": at,
                "updated_at": at,
                "version": task["version"] + 1,
            }
            acted = True
        return task, acted

    def cancel(self, task_id, key, request):
        def action(conn, _):
            task, _ = self._cancel_task_in_tx(conn, task_id, self.clock())
            meaning = {
                "CANCELLED": "已取消",
                "SUCCEEDED": "已成功，取消未生效",
                "UNCERTAIN": "结果不确定，需人工核对",
            }.get(
                task["status"],
                "任务已经结束" if task["status"] in TERMINAL else "取消请求已记录，等待安全停止",
            )
            return {"task_id": task_id, "status": task["status"], "message": meaning}

        return self.mutate(
            f"POST:/tasks/{{task_id}}/cancel:{task_id}", key, request, lambda: None, action
        )

    def resolve(self, task_id, key, request: ResolutionRequest):
        def prepare():
            with self.database.read() as conn:
                task = db.get(conn, db.tasks, task_id)
                if task["status"] != "UNCERTAIN":
                    raise Problem("resolve_conflict", "仅可处置 UNCERTAIN", 409)
                attempt = db.get(conn, db.attempts, task["current_attempt_id"])
            if request.conclusion != "uncertain":
                platform = task["snapshot"]["target"]["platform"]
                get_platform(platform)
                if platform in ("bilibili", "baidu", "gdrive"):
                    refs = [ref.strip() for ref in request.evidence_refs if ref.strip()]
                    if not attempt["exit_confirmed"] or not refs:
                        raise Problem(
                            "insufficient_evidence",
                            "人工处置需要旧执行树退出记录和明确核验依据",
                            409,
                        )
                    return attempt["id"], refs
                if platform != "fake":
                    raise Problem("unsupported_platform", f"不支持人工处置平台: {platform}", 409)
                ref = f"fake://{attempt['execution_id']}/observation"
                if not attempt["exit_confirmed"] or ref not in request.evidence_refs:
                    raise Problem(
                        "insufficient_evidence", "需要旧执行退出记录及对应模拟观察依据", 409
                    )
                try:
                    evidence = json.loads(
                        Path(attempt["execution"]["evidence_path"]).read_text(encoding="utf-8")
                    )
                except (OSError, ValueError, KeyError) as exc:
                    raise Problem("insufficient_evidence", "模拟观察依据不可查询", 409) from exc
                if evidence != {
                    "fake": True,
                    "execution_id": attempt["execution_id"],
                    "outcome": request.conclusion,
                }:
                    raise Problem("insufficient_evidence", "模拟观察依据不支持该结论", 409)
            return attempt["id"], request.evidence_refs

        def action(conn, prepared):
            attempt_id, refs = prepared
            task = db.get(conn, db.tasks, task_id)
            attempt = db.get(conn, db.attempts, attempt_id)
            if (
                task["status"] != "UNCERTAIN"
                or task["version"] != request.expected_task_version
                or task["current_attempt_id"] != attempt_id
            ):
                raise Problem("version_conflict", "任务状态或版本已经变化", 409)
            if request.conclusion != "uncertain" and not attempt["exit_confirmed"]:
                raise Problem("exit_unconfirmed", "旧执行尚未确认退出", 409)
            resolution_id, at = uid(), self.clock()
            platform = task["snapshot"]["target"]["platform"]
            get_platform(platform)
            source = f"manual-{platform}"
            conn.execute(
                insert(db.resolutions).values(
                    id=resolution_id,
                    task_id=task_id,
                    attempt_id=attempt_id,
                    conclusion=request.conclusion,
                    reason=request.reason,
                    evidence_refs=refs,
                    source=source,
                    created_at=at,
                )
            )
            if request.conclusion != "uncertain":
                task = task_state(
                    conn,
                    task,
                    request.conclusion.upper(),
                    at,
                    payload={"resolution_id": resolution_id, "source": source},
                )
                if request.conclusion == "succeeded":
                    conn.execute(
                        insert(db.receipts).values(
                            id=uid(),
                            task_id=task_id,
                            attempt_id=attempt_id,
                            source="manual",
                            fake=platform == "fake",
                            evidence=refs,
                        )
                    )
                    if platform == "bilibili":
                        collections.register_receipt(conn, task, None)
            else:
                conn.execute(
                    update(db.tasks)
                    .where(db.tasks.c.id == task_id)
                    .values(version=task["version"] + 1, updated_at=at)
                )
            db.add_event(
                conn,
                task_id,
                "task.resolved",
                {"resolution_id": resolution_id, "conclusion": request.conclusion},
                task_id=task_id,
                attempt_id=attempt_id,
                at=at,
            )
            return {"resolution_id": resolution_id, "task_id": task_id, "status": task["status"]}

        return self.mutate(
            f"POST:/tasks/{{task_id}}/resolve:{task_id}", key, request, prepare, action
        )

    @staticmethod
    def _work_summaries(conn, work_ids):
        status_by_work: dict[str, dict[str, int]] = {wid: {} for wid in work_ids}
        col_by_work: dict[str, dict[str, int]] = {wid: {} for wid in work_ids}
        if not work_ids:
            return status_by_work, col_by_work
        lg, t = db.ledgers.c, db.tasks.c
        dl, d = db.directory_ledgers.c, db.directory_operations.c
        cj = db.collection_jobs.c
        col_name = t.snapshot["collection_name"].as_string()
        col_state = func.coalesce(cj.state, "awaiting_upload").label("collection_state")
        for part in db.chunks(work_ids):
            for row in conn.execute(
                select(lg.work_id, t.status, func.count().label("cnt"))
                .select_from(db.ledgers.join(db.tasks, lg.current_task_id == t.id))
                .where(lg.work_id.in_(part))
                .group_by(lg.work_id, t.status)
            ):
                bucket = status_by_work[row.work_id]
                bucket[row.status] = bucket.get(row.status, 0) + row.cnt
            for row in conn.execute(
                select(dl.work_id, d.status, func.count().label("cnt"))
                .select_from(
                    db.directory_ledgers.join(
                        db.directory_operations, dl.current_operation_id == d.id
                    )
                )
                .where(dl.work_id.in_(part))
                .group_by(dl.work_id, d.status)
            ):
                bucket = status_by_work[row.work_id]
                bucket[row.status] = bucket.get(row.status, 0) + row.cnt
            for row in conn.execute(
                select(lg.work_id, col_state, func.count().label("cnt"))
                .select_from(
                    db.ledgers.join(db.tasks, lg.current_task_id == t.id).outerjoin(
                        db.collection_jobs, cj.task_id == t.id
                    )
                )
                .where(lg.work_id.in_(part), col_name.is_not(None), col_name != "")
                .group_by(lg.work_id, col_state)
            ):
                bucket = col_by_work[row.work_id]
                bucket[row.collection_state] = bucket.get(row.collection_state, 0) + row.cnt
        return status_by_work, col_by_work

    @staticmethod
    def _format_work(work, directory, status_counts, collection_counts):
        progress = aggregate_counts(status_counts)
        if progress["status"] == "SUCCEEDED" and set(collection_counts) - {"joined"}:
            progress["status"] = (
                "NEEDS_ATTENTION"
                if set(collection_counts) & {"failed", "uncertain", "needs_id"}
                else "IN_PROGRESS"
            )
        return {
            **{
                key: value
                for key, value in work.items()
                if value is not None or key not in ("config_version", "manifest_path", "source")
            },
            **progress,
            **({"collection_counts": collection_counts} if collection_counts else {}),
            "directory": directory,
        }

    def work(self, work_id):
        with self.database.read() as conn:
            work = db.get(conn, db.works, work_id)
            status_by_work, col_by_work = self._work_summaries(conn, [work_id])
            root = db.get(conn, db.roots, work["root_id"])
            return self._format_work(
                work, root["directory"], status_by_work[work_id], col_by_work[work_id]
            )

    def work_page(self, limit=50, cursor=None):
        if not 1 <= limit <= 200:
            raise Problem("invalid_page", "limit 范围为 1—200")
        statement = select(db.works)
        if cursor:
            statement = statement.where(db.works.c.id > cursor)
        with self.database.read() as conn:
            rows = db.many(conn, statement.order_by(db.works.c.id).limit(limit + 1))
            has_more = len(rows) > limit
            page_rows = rows[:limit]
            if not page_rows:
                return {"items": [], "next_cursor": None}
            work_ids = [w["id"] for w in page_rows]
            root_ids = [w["root_id"] for w in page_rows]
            roots = {
                r["id"]: r["directory"]
                for r in db.many_in(conn, select(db.roots), db.roots.c.id, root_ids)
            }
            status_by_work, col_by_work = self._work_summaries(conn, work_ids)
            items = [
                self._format_work(
                    w, roots[w["root_id"]], status_by_work[w["id"]], col_by_work[w["id"]]
                )
                for w in page_rows
            ]
        return {
            "items": items,
            "next_cursor": page_rows[-1]["id"] if has_more else None,
        }

    def _task_in_conn(self, conn, task_id):
        task = db.get(conn, db.tasks, task_id)
        task["attempt"] = (
            db.get(conn, db.attempts, task["current_attempt_id"])
            if task["current_attempt_id"]
            else None
        )
        task["receipt"] = db.one(conn, select(db.receipts).where(db.receipts.c.task_id == task_id))
        if task["attempt"] and task["snapshot"]["target"]["platform"] == "fake":
            task["evidence_ref"] = f"fake://{task['attempt']['execution_id']}/observation"
        collections.attach(conn, [task])
        self.restore_manifests(conn, [task])
        return task

    def task(self, task_id):
        with self.database.read() as conn:
            return self._task_in_conn(conn, task_id)

    def task_detail(self, task_id, remote_queries):
        """单只读事务内装配任务详情与可执行动作，直接复用已加载对象。"""
        with self.database.read() as conn:
            data = self._task_in_conn(conn, task_id)
            actions = self._available_actions_in_conn(conn, data, attempt=data["attempt"])
            if data.get("collection"):
                retryable = data["collection"]["state"] in ("failed", "uncertain")
                actions["collection/retry"] = {
                    "allowed": retryable,
                    "reason": None if retryable else "当前无需重试归集",
                }
                if retryable:
                    sequence = collections.confirmation_sequence(conn, task_id)
                    if sequence is not None:
                        actions["collection/retry"]["confirmation_sequence"] = sequence
            query_reason = None
            try:
                remote_queries.prepare(
                    task_id,
                    conn=conn,
                    task=data,
                    attempt=data["attempt"],
                    receipt=data["receipt"],
                )
            except Problem as exc:
                query_reason = exc.message
            actions["query"] = {"allowed": query_reason is None, "reason": query_reason}
            return {**data, "available_actions": actions}

    def _directory_actions(self, conn, op):
        ledger = db.get(conn, db.directory_ledgers, op["ledger_id"])
        resubmit_reason = None
        if op["status"] not in DEFINITE or ledger["current_operation_id"] != op["id"]:
            resubmit_reason = "只可重提结果明确的当前目录操作"
        cancel_reason = None
        if op["status"] in TERMINAL:
            cancel_reason = "目录操作已经结束或需要核验"
        elif op["cancel_requested_at"] is not None:
            cancel_reason = "已请求取消"
        return {
            name: {"allowed": reason is None, "reason": reason}
            for name, reason in {
                "cancel": cancel_reason,
                "resubmit": resubmit_reason,
                "resolve": None if op["status"] == "UNCERTAIN" else "目录操作无需人工核验",
            }.items()
        }

    def _directory_operation_in_conn(self, conn, operation_id):
        op = db.get(conn, db.directory_operations, operation_id)
        op["attempt"] = (
            db.get(conn, db.directory_attempts, op["current_attempt_id"])
            if op["current_attempt_id"]
            else None
        )
        op["engine_operation"] = db.one(
            conn,
            select(db.engine_operations).where(
                db.engine_operations.c.directory_operation_id == operation_id,
                db.engine_operations.c.submission_round == op["submission_round"],
            ),
        )
        op["available_actions"] = self._directory_actions(conn, op)
        self.restore_manifests(conn, [op])
        return op

    def directory_operation(self, operation_id):
        with self.database.read() as conn:
            return self._directory_operation_in_conn(conn, operation_id)

    def directory_operation_detail(self, operation_id, remote_queries):
        """单只读事务内装配目录操作详情与远端查询资格。"""
        with self.database.read() as conn:
            data = self._directory_operation_in_conn(conn, operation_id)
            actions = dict(data["available_actions"])
            query_reason = None
            try:
                remote_queries.prepare_directory(
                    operation_id, conn=conn, op=data, attempt=data["attempt"]
                )
            except Problem as exc:
                query_reason = exc.message
            actions["query"] = {"allowed": query_reason is None, "reason": query_reason}
            return {**data, "available_actions": actions}

    def _cancel_directory_in_tx(self, conn, operation_id, at, *, op=None):
        op = op if op is not None else db.get(conn, db.directory_operations, operation_id)
        acted = False
        if op["status"] not in TERMINAL:
            if op["status"] in ("WAITING_DEPENDENCY", "QUEUED", "RETRY_WAIT"):
                op = directory_state(conn, op, "CANCELLED", at, cancel_requested_at=at)
                cascade_block_dependents(conn, operation_id, "parent_directory_cancelled", at)
                acted = True
            elif op["cancel_requested_at"] is None:
                conn.execute(
                    update(db.directory_operations)
                    .where(db.directory_operations.c.id == operation_id)
                    .values(cancel_requested_at=at, updated_at=at, version=op["version"] + 1)
                )
                db.add_event(
                    conn,
                    operation_id,
                    "directory_operation.cancel_requested",
                    directory_operation_id=operation_id,
                    directory_attempt_id=op["current_attempt_id"],
                    at=at,
                )
                op = {
                    **op,
                    "cancel_requested_at": at,
                    "updated_at": at,
                    "version": op["version"] + 1,
                }
                acted = True
        return op, acted

    def cancel_directory_operation(self, operation_id, key, request):
        def action(conn, _):
            op, _ = self._cancel_directory_in_tx(conn, operation_id, self.clock())
            meaning = {
                "CANCELLED": "已取消",
                "SUCCEEDED": "已成功，取消未生效",
                "UNCERTAIN": "结果不确定，需人工核对",
            }.get(
                op["status"],
                "目录操作已经结束" if op["status"] in TERMINAL else "取消请求已记录，等待安全停止",
            )
            return {
                "directory_operation_id": operation_id,
                "status": op["status"],
                "message": meaning,
            }

        return self.mutate(
            f"POST:/directory-operations/{{operation_id}}/cancel:{operation_id}",
            key,
            request,
            lambda: None,
            action,
        )

    def resubmit_directory_operation(self, operation_id, key, request: Submission):
        def prepare():
            with self.database.read() as conn:
                old = db.get(conn, db.directory_operations, operation_id)
            return self.current_description(
                old["work_id"], request, previous=operation_id, directory_op=True
            )

        def action(conn, prepared):
            old = db.get(conn, db.directory_operations, operation_id)
            ledger = db.get(conn, db.directory_ledgers, old["ledger_id"])
            if old["status"] not in DEFINITE or ledger["current_operation_id"] != operation_id:
                raise Problem(
                    "resubmit_conflict",
                    "只可重新提交结果明确的当前目录操作",
                    409,
                    {"current_operation_id": ledger["current_operation_id"]},
                )
            work_id = old["work_id"]
            matched = [
                item
                for item in prepared.get("expanded_directories", [])
                if all(ledger[k] == v for k, v in self.directory_identity(work_id, item).items())
            ]
            if len(matched) != 1:
                raise Problem("submission_removed", "原目录操作的单元、目录或目标已经移除或改变")
            dir_item = matched[0]
            parent_op = self._matching_parent(conn, prepared, dir_item)
            saved = self.save_work(conn, prepared, preserve_file_registration=True)
            batch_id = uid()
            created_dir = self.create_directory_operation(
                conn,
                dir_item,
                ledger,
                prepared,
                saved,
                request,
                parent_operation_id=parent_op["id"] if parent_op else None,
                parent_status=parent_op["status"] if parent_op else None,
                previous=operation_id,
                batch_id=batch_id,
            )
            conn.execute(
                insert(db.submission_batches).values(
                    id=batch_id,
                    work_id=work_id,
                    root_id=saved["root_id"],
                    config_version=prepared.get("config_version"),
                    manifest_snapshot={
                        "resubmit_of_directory_operation": operation_id,
                        "manifest": self._frozen_manifest(prepared),
                    },
                    source=prepared.get("source"),
                    kind="file_set",
                    execution_type=request.execution_type,
                    created_at=self.clock(),
                )
            )
            conn.execute(
                insert(db.batch_members).values(
                    id=uid(),
                    batch_id=batch_id,
                    member_kind="directory_operation",
                    task_id=None,
                    directory_operation_id=created_dir["directory_operation_id"],
                    ownership="owned",
                    position=0,
                )
            )
            return {
                "work_id": work_id,
                "batch_id": batch_id,
                "directory_operation_id": created_dir["directory_operation_id"],
                "previous_operation_id": operation_id,
                "submission_round": created_dir["submission_round"],
                "status": created_dir["status"],
                "engine_operation_id": created_dir["engine_operation_id"],
            }

        return self.mutate(
            f"POST:/directory-operations/{{operation_id}}/resubmit:{operation_id}",
            key,
            request,
            prepare,
            action,
            201,
        )

    def _verify_gdrive_directory_resolution(
        self,
        op: dict,
        account: dict,
        parent_op: dict | None,
        engine_op: dict | None,
        requested_fs_id: str | None,
    ) -> str:
        from upload_platform.adapters.gdrive.runtime import inspect_operation, stat_remote_file

        expected_uid = op["snapshot"]["target"]["expected_uid"]
        locked_target_dir_id = (
            op["snapshot"]["target"]["options"].get("remote_directory_id")
            if op["parent_operation_id"] is None
            else None
        )
        candidate = requested_fs_id
        if candidate is None:
            obs = op.get("last_observation")
            if (
                isinstance(obs, dict)
                and obs.get("platform") == "gdrive"
                and obs.get("verified_uid") == expected_uid
                and obs.get("exists") is True
                and isinstance(obs.get("remote_fs_id"), str)
            ):
                candidate = obs["remote_fs_id"].strip()
        if candidate is None and engine_op is not None:
            inspected = inspect_operation(self.database.config, engine_op["id"])
            if isinstance(inspected, dict) and inspected.get("found"):
                op_rec = inspected.get("operation") or {}
                segs = op_rec.get("segments") if isinstance(op_rec.get("segments"), list) else []
                expected_seg_count = len([s for s in op["remote_path"].split("/") if s])
                if segs and len(segs) == expected_seg_count and isinstance(segs[-1], dict):
                    candidate = segs[-1].get("resolved_folder_id") or segs[-1].get(
                        "preallocated_file_id"
                    )
                else:
                    candidate = op_rec.get("preallocated_file_id")
        if candidate is None and locked_target_dir_id:
            candidate = locked_target_dir_id

        if (
            not isinstance(candidate, str)
            or not candidate.strip()
            or candidate.strip() == "root"
            or not GDRIVE_REMOTE_FS_ID_PATTERN.fullmatch(candidate.strip())
        ):
            raise Problem(
                "insufficient_evidence",
                "Google Drive 目录人工确认成功必须提供或可查回合法的远端文件夹 ID",
                409,
            )
        candidate = candidate.strip()
        if locked_target_dir_id and candidate != locked_target_dir_id:
            raise Problem(
                "invalid_remote_directory",
                "人工指定的文件夹 ID 与目标锁定的 remote_directory_id 不一致",
                409,
            )

        segments = [s for s in op["remote_path"].split("/") if s]
        if not segments:
            raise Problem("invalid_remote_directory", "无效的目录操作路径", 409)

        def _fetch_item(fid: str) -> dict:
            queried = stat_remote_file(self.database.config, account, fid, database=self.database)
            raw_item = queried.get("item")
            if not isinstance(raw_item, dict):
                raise Problem("invalid_remote_directory", "无法读取远端目录元数据", 409)
            return raw_item

        if op["parent_operation_id"] is not None:
            parent_fid = (parent_op.get("remote_fs_id") or "").strip() if parent_op else ""
            if (
                not parent_fid
                or parent_fid == "root"
                or not GDRIVE_REMOTE_FS_ID_PATTERN.fullmatch(parent_fid)
            ):
                raise Problem(
                    "parent_directory_missing",
                    "父目录操作尚未具备有效远端文件夹 ID，请先完成父目录核验",
                    409,
                )
            leaf = _fetch_item(candidate)
            if (
                leaf.get("exists") is not True
                or leaf.get("trashed") is True
                or leaf.get("is_dir") is not True
                or leaf.get("owned_by_me") is not True
                or bool(leaf.get("drive_id"))
                or leaf.get("writable") is not True
                or leaf.get("name") != segments[-1]
                or parent_fid not in (leaf.get("parents") or [])
            ):
                raise Problem(
                    "invalid_remote_directory",
                    "指定的远端文件夹不存在、非本人个人云盘可写文件夹或名称/父目录与目标不符",
                    409,
                )
            return candidate

        # 顶层基准目录操作：从末层沿着 parents 向上核验每一层名称与归属直至真实 root_folder_id
        real_root_id = (account.get("preferences") or {}).get("root_folder_id")
        if not isinstance(real_root_id, str) or not real_root_id:
            root_stat = stat_remote_file(
                self.database.config, account, "root", database=self.database
            )
            real_root_id = root_stat.get("file_id")
        if not isinstance(real_root_id, str) or not real_root_id:
            raise Problem("invalid_remote_directory", "无法解析 Google Drive 根目录真实 ID", 503)

        current_id = candidate
        for idx in range(len(segments) - 1, -1, -1):
            node = _fetch_item(current_id)
            is_leaf = idx == len(segments) - 1
            if (
                node.get("exists") is not True
                or node.get("trashed") is True
                or node.get("is_dir") is not True
                or node.get("owned_by_me") is not True
                or bool(node.get("drive_id"))
                or (is_leaf and node.get("writable") is not True)
                or node.get("name") != segments[idx]
            ):
                raise Problem(
                    "invalid_remote_directory",
                    "指定的远端文件夹不存在、非本人个人云盘可写文件夹或路径层级名称与目标不符",
                    409,
                )
            parents = node.get("parents") or []
            if idx == 0:
                if real_root_id not in parents:
                    raise Problem(
                        "invalid_remote_directory",
                        "指定的远端文件夹顶层父目录不在账号个人云盘根目录下",
                        409,
                    )
            else:
                if not parents or not isinstance(parents[0], str):
                    raise Problem("invalid_remote_directory", "指定的远端文件夹缺少父目录链", 409)
                current_id = parents[0]
        return candidate

    def resolve_directory_operation(self, operation_id, key, request: DirectoryResolutionRequest):
        def prepare():
            with self.database.read() as conn:
                op = db.get(conn, db.directory_operations, operation_id)
                if op["status"] != "UNCERTAIN":
                    raise Problem("resolve_conflict", "仅可处置 UNCERTAIN 目录操作", 409)
                attempt = (
                    db.get(conn, db.directory_attempts, op["current_attempt_id"])
                    if op["current_attempt_id"]
                    else None
                )
                account = db.get(conn, db.accounts, op["account_id"])
                parent_op = (
                    db.get(conn, db.directory_operations, op["parent_operation_id"])
                    if op["parent_operation_id"]
                    else None
                )
                engine_op = db.one(
                    conn,
                    select(db.engine_operations).where(
                        db.engine_operations.c.directory_operation_id == operation_id,
                        db.engine_operations.c.submission_round == op["submission_round"],
                    ),
                )
            platform = op["snapshot"]["target"]["platform"]
            get_platform(platform)
            if request.conclusion != "uncertain":
                refs = [ref.strip() for ref in request.evidence_refs if ref.strip()]
                if attempt is None or not attempt["exit_confirmed"] or not refs:
                    raise Problem(
                        "insufficient_evidence",
                        "人工处置目录操作需要旧执行树退出记录和明确核验依据",
                        409,
                    )
                verified_fs_id = None
                if request.conclusion == "succeeded":
                    if platform == "gdrive":
                        verified_fs_id = self._verify_gdrive_directory_resolution(
                            op, account, parent_op, engine_op, request.remote_fs_id
                        )
                    elif platform == "baidu" and request.remote_fs_id is not None:
                        if not BAIDU_REMOTE_FS_ID_PATTERN.fullmatch(request.remote_fs_id):
                            raise Problem(
                                "invalid_remote_directory", "百度网盘目录 fs_id 必须为正整数", 400
                            )
                        verified_fs_id = request.remote_fs_id
                return attempt["id"], refs, verified_fs_id
            return (attempt["id"] if attempt else None), request.evidence_refs, None

        def action(conn, prepared):
            attempt_id, refs, verified_fs_id = prepared
            op = db.get(conn, db.directory_operations, operation_id)
            attempt = (
                db.get(conn, db.directory_attempts, attempt_id) if attempt_id is not None else None
            )
            if (
                op["status"] != "UNCERTAIN"
                or op["version"] != request.expected_version
                or op["current_attempt_id"] != attempt_id
            ):
                raise Problem("version_conflict", "目录操作状态或版本已经变化", 409)
            if request.conclusion != "uncertain" and (
                attempt is None or not attempt["exit_confirmed"]
            ):
                raise Problem("exit_unconfirmed", "旧执行尚未确认退出", 409)
            resolution_id, at = uid(), self.clock()
            platform = op["snapshot"]["target"]["platform"]
            get_platform(platform)
            source = f"manual-{platform}"
            conn.execute(
                insert(db.resolutions).values(
                    id=resolution_id,
                    task_id=None,
                    attempt_id=None,
                    directory_operation_id=operation_id,
                    directory_attempt_id=attempt_id,
                    conclusion=request.conclusion,
                    reason=request.reason,
                    evidence_refs=refs,
                    source=source,
                    created_at=at,
                )
            )
            if request.conclusion != "uncertain":
                extra = {}
                if request.conclusion == "succeeded":
                    extra["result_source"] = "manual"
                    if verified_fs_id is not None:
                        extra["remote_fs_id"] = verified_fs_id
                op = directory_state(
                    conn,
                    op,
                    request.conclusion.upper(),
                    at,
                    payload={"resolution_id": resolution_id, "source": source},
                    **extra,
                )
            else:
                conn.execute(
                    update(db.directory_operations)
                    .where(db.directory_operations.c.id == operation_id)
                    .values(version=op["version"] + 1, updated_at=at)
                )
            db.add_event(
                conn,
                operation_id,
                "directory_operation.resolved",
                {"resolution_id": resolution_id, "conclusion": request.conclusion},
                directory_operation_id=operation_id,
                directory_attempt_id=attempt_id,
                at=at,
            )
            return {
                "resolution_id": resolution_id,
                "directory_operation_id": operation_id,
                "status": op["status"],
            }

        return self.mutate(
            f"POST:/directory-operations/{{operation_id}}/resolve:{operation_id}",
            key,
            request,
            prepare,
            action,
        )

    @staticmethod
    def _event_page(conn, *, aggregate_id, owner_col, after=None, before=None, limit=50):
        if not 1 <= limit <= 200:
            raise Problem("invalid_cursor", "事件游标或 limit 无效")
        if after is not None and before is not None:
            raise Problem("invalid_cursor", "after_sequence 与 before_sequence 不能同时使用")
        if after is not None and after < 0:
            raise Problem("invalid_cursor", "事件游标或 limit 无效")
        if before is not None and before <= 0:
            raise Problem("invalid_cursor", "事件游标或 limit 无效")
        base = select(db.events).where(
            db.events.c.aggregate_id == aggregate_id,
            owner_col == aggregate_id,
        )
        if after is not None:
            rows = db.many(
                conn,
                base.where(db.events.c.sequence > after)
                .order_by(db.events.c.sequence.asc())
                .limit(limit + 1),
            )
            has_more = len(rows) > limit
            items = rows[:limit]
            next_sequence = items[-1]["sequence"] if items else after
        else:
            if before is not None:
                base = base.where(db.events.c.sequence < before)
            rows = db.many(
                conn,
                base.order_by(db.events.c.sequence.desc()).limit(limit + 1),
            )
            has_more = len(rows) > limit
            items = list(reversed(rows[:limit]))
            next_sequence = items[-1]["sequence"] if items else 0
        return {
            "items": items,
            "next_sequence": next_sequence,
            "earliest_sequence": items[0]["sequence"] if items else None,
            "has_more": has_more,
        }

    def directory_event_page(self, operation_id, after=None, limit=50, *, before=None):
        with self.database.read() as conn:
            db.get(conn, db.directory_operations, operation_id)
            return self._event_page(
                conn,
                aggregate_id=operation_id,
                owner_col=db.events.c.directory_operation_id,
                after=after,
                before=before,
                limit=limit,
            )

    def batch_list(self, *, limit: int = 20, cursor: str | None = None, work_id: str | None = None):
        from sqlalchemy import tuple_

        if not 1 <= limit <= 200:
            raise Problem("invalid_cursor", "分页 limit 必须在 1 到 200 之间")
        cursor_pair = None
        if cursor:
            try:
                ts_str, cid = cursor.split("|", 1)
                cursor_pair = (float(ts_str), cid)
            except ValueError as exc:
                raise Problem("invalid_cursor", "批次分页游标无效") from exc
        b = db.submission_batches.c
        title_expr = func.coalesce(
            b.manifest_snapshot[("manifest", "work", "title")].as_string(),
            b.manifest_snapshot[("work", "title")].as_string(),
        ).label("title")
        with self.database.read() as conn:
            query = select(
                b.id,
                b.work_id,
                title_expr,
                b.kind,
                b.execution_type,
                b.created_at,
            )
            if work_id:
                query = query.where(b.work_id == work_id)
            if cursor_pair is not None:
                query = query.where(tuple_(b.created_at, b.id) < cursor_pair)
            rows = db.many(
                conn,
                query.order_by(b.created_at.desc(), b.id.desc()).limit(limit + 1),
            )
            has_more = len(rows) > limit
            rows = rows[:limit]
            batch_ids = [r["id"] for r in rows]
            members_by_batch: dict[str, list[dict]] = {bid: [] for bid in batch_ids}
            task_ids: set[str] = set()
            dir_ids: set[str] = set()
            if batch_ids:
                for member in db.many_in(
                    conn,
                    select(
                        db.batch_members.c.batch_id,
                        db.batch_members.c.member_kind,
                        db.batch_members.c.task_id,
                        db.batch_members.c.directory_operation_id,
                    ),
                    db.batch_members.c.batch_id,
                    batch_ids,
                ):
                    members_by_batch[member["batch_id"]].append(member)
                    if member["task_id"]:
                        task_ids.add(member["task_id"])
                    if member["directory_operation_id"]:
                        dir_ids.add(member["directory_operation_id"])
            task_status = (
                {
                    r["id"]: r["status"]
                    for r in db.many_in(
                        conn,
                        select(db.tasks.c.id, db.tasks.c.status),
                        db.tasks.c.id,
                        task_ids,
                    )
                }
                if task_ids
                else {}
            )
            dir_status = (
                {
                    r["id"]: r["status"]
                    for r in db.many_in(
                        conn,
                        select(db.directory_operations.c.id, db.directory_operations.c.status),
                        db.directory_operations.c.id,
                        dir_ids,
                    )
                }
                if dir_ids
                else {}
            )
        items = []
        for row in rows:
            members = members_by_batch[row["id"]]
            t_statuses = [
                task_status[m["task_id"]]
                for m in members
                if m["member_kind"] == "task" and m["task_id"] in task_status
            ]
            d_statuses = [
                dir_status[m["directory_operation_id"]]
                for m in members
                if m["member_kind"] == "directory_operation"
                and m["directory_operation_id"] in dir_status
            ]
            progress = aggregate(t_statuses + d_statuses)
            items.append(
                {
                    "id": row["id"],
                    "work_id": row["work_id"],
                    "title": row["title"],
                    "kind": row["kind"],
                    "execution_type": row["execution_type"],
                    "created_at": row["created_at"],
                    "status": progress["status"],
                    "counts": progress["counts"],
                    "task_count": len(t_statuses),
                    "directory_count": len(d_statuses),
                }
            )
        next_cursor = f"{rows[-1]['created_at']}|{rows[-1]['id']}" if has_more and rows else None
        return {"items": items, "next_cursor": next_cursor}

    def batch(self, batch_id):
        with self.database.read() as conn:
            batch = db.get(conn, db.submission_batches, batch_id)
            members = db.many(
                conn,
                select(db.batch_members)
                .where(db.batch_members.c.batch_id == batch_id)
                .order_by(db.batch_members.c.position),
            )
            task_ids = [m["task_id"] for m in members if m["member_kind"] == "task"]
            dir_ids = [
                m["directory_operation_id"]
                for m in members
                if m["member_kind"] == "directory_operation"
            ]
            task_map = (
                {
                    row["id"]: row
                    for row in db.many_in(conn, select(db.tasks), db.tasks.c.id, task_ids)
                }
                if task_ids
                else {}
            )
            dir_map = (
                {
                    row["id"]: row
                    for row in db.many_in(
                        conn,
                        select(db.directory_operations),
                        db.directory_operations.c.id,
                        dir_ids,
                    )
                }
                if dir_ids
                else {}
            )
            ordered_tasks = [task_map[tid] for tid in task_ids if tid in task_map]
            if ordered_tasks:
                collections.attach(conn, ordered_tasks)
            ordered_dirs = [dir_map[did] for did in dir_ids if did in dir_map]
            self.strip_manifests(ordered_tasks + ordered_dirs)
            progress = aggregate(
                [row["status"] for row in ordered_tasks] + [row["status"] for row in ordered_dirs]
            )
            return {
                **batch,
                **progress,
                "members": members,
                "tasks": ordered_tasks,
                "directory_operations": ordered_dirs,
            }

    def cancel_batch(self, batch_id, key, request):
        def action(conn, _):
            db.get(conn, db.submission_batches, batch_id)
            at = self.clock()
            members = db.many(
                conn,
                select(db.batch_members)
                .where(
                    db.batch_members.c.batch_id == batch_id,
                    db.batch_members.c.ownership == "owned",
                )
                .order_by(db.batch_members.c.position),
            )
            cancelled_tasks, cancelled_dirs = [], []
            # 先取消任务，再按位置逆序取消目录（子目录优先于父目录），
            # 确保同一批次内自有子项落为 CANCELLED，同时仍对其余外部依赖级联 BLOCKED。
            task_members = [m for m in members if m["member_kind"] == "task"]
            dir_members = [m for m in members if m["member_kind"] == "directory_operation"]
            task_map = {
                row["id"]: row
                for row in db.many_in(
                    conn,
                    select(db.tasks),
                    db.tasks.c.id,
                    [m["task_id"] for m in task_members],
                )
            }
            dir_map = {
                row["id"]: row
                for row in db.many_in(
                    conn,
                    select(db.directory_operations),
                    db.directory_operations.c.id,
                    [m["directory_operation_id"] for m in dir_members],
                )
            }
            for member in task_members:
                tid = member["task_id"]
                task, acted = self._cancel_task_in_tx(
                    conn, tid, at, allow_barrier_skip=True, task=task_map.get(tid)
                )
                if acted:
                    cancelled_tasks.append(task["id"])
            for member in reversed(dir_members):
                did = member["directory_operation_id"]
                op, acted = self._cancel_directory_in_tx(conn, did, at, op=dir_map.get(did))
                if acted:
                    cancelled_dirs.append(op["id"])
            cancelled_dirs.reverse()
            return {
                "batch_id": batch_id,
                "cancelled_task_ids": cancelled_tasks,
                "cancelled_directory_operation_ids": cancelled_dirs,
            }

        return self.mutate(
            f"POST:/batches/{{batch_id}}/cancel:{batch_id}",
            key,
            request,
            lambda: None,
            action,
        )

    def listing(self, relation, limit=50, cursor=None, **filters):
        if not 1 <= limit <= 200:
            raise Problem("invalid_page", "limit 范围为 1—200")
        statement = select(relation).where(
            *[relation.c[k] == v for k, v in filters.items() if v is not None]
        )
        if cursor:
            statement = statement.where(relation.c.id > cursor)
        with self.database.read() as conn:
            items = db.many(conn, statement.order_by(relation.c.id).limit(limit + 1))
            if relation is db.tasks:
                collections.attach(conn, items)
                self.strip_manifests(items[:limit])
        return {
            "items": items[:limit],
            "next_cursor": items[limit - 1]["id"] if len(items) > limit else None,
        }

    def event_page(self, task_id, after=None, limit=50, *, before=None):
        with self.database.read() as conn:
            db.get(conn, db.tasks, task_id)
            return self._event_page(
                conn,
                aggregate_id=task_id,
                owner_col=db.events.c.task_id,
                after=after,
                before=before,
                limit=limit,
            )
