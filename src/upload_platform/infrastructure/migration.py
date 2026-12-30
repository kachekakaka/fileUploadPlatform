"""数据库跨版本一步升级（v7 → v8、v6 → v8 与 0.2.0 格式 v5 → v8）、一致备份、阶段恢复与安全回退。"""

from contextlib import closing, contextmanager
from functools import lru_cache
from hashlib import blake2b
import json
import os
from pathlib import Path
import shutil
import sqlite3
from uuid import UUID

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    Float,
    ForeignKey,
    Index,
    Integer,
    JSON,
    MetaData,
    String,
    Table,
    UniqueConstraint,
    create_engine,
)
from sqlalchemy.schema import CreateIndex, CreateTable

from upload_platform.domain.core import Problem, canonical, now, uid
from upload_platform.infrastructure import database as db
from upload_platform.infrastructure.files import is_reparse_point, lexical_root, write_json


MIGRATION_STATE_FILENAME = "migration-state.json"
MIGRATION_LOCK_FILENAME = "migration.lock"
V5_SCHEMA_VERSION = 5
V6_SCHEMA_VERSION = 6
V7_SCHEMA_VERSION = 7
V5_TASK_STATES = (
    "QUEUED",
    "CLAIMED",
    "VALIDATING",
    "RUNNING",
    "RETRY_WAIT",
    "RECOVERY_PENDING",
    "UNCERTAIN",
    "SUCCEEDED",
    "FAILED",
    "CANCELLED",
    "EXPIRED",
)
V5_ATTEMPT_STATES = (
    "CREATED",
    "STARTING",
    "RUNNING",
    "RETRYABLE_FAILURE",
    "PERMANENT_FAILURE",
    "SUCCEEDED",
    "UNCERTAIN",
    "CANCELLED",
)
V6_TASK_STATES = (
    "WAITING_DEPENDENCY",
    "QUEUED",
    "CLAIMED",
    "VALIDATING",
    "RUNNING",
    "RETRY_WAIT",
    "RECOVERY_PENDING",
    "UNCERTAIN",
    "SUCCEEDED",
    "FAILED",
    "CANCELLED",
    "EXPIRED",
    "BLOCKED",
)
V6_DIRECTORY_STATES = V6_TASK_STATES
V6_ATTEMPT_STATES = V5_ATTEMPT_STATES
V5_TRACKED_BUSINESS_TABLES = (
    "accounts",
    "upload_works",
    "tasks",
    "idempotency_keys",
    "collection_jobs",
    "events",
    "leases",
)
TRACKED_BUSINESS_TABLES = (
    "accounts",
    "upload_works",
    "tasks",
    "directory_operations",
    "submission_batches",
    "idempotency_keys",
    "collection_jobs",
    "events",
    "leases",
)
_V7_NEW_INDEXES = (
    "upload_works_created_id",
    "dir_ops_claim_due",
    "dir_ops_waiting_parent",
    "dir_ops_work_id",
    "tasks_claim_due",
    "tasks_waiting_parent",
    "tasks_created_id",
    "tasks_work_id",
    "tasks_status_created",
    "tasks_account_created",
    "tasks_incidents_updated",
    "submission_batches_created_id",
    "submission_batches_reuse",
    "leases_active_attempt",
    "leases_active_dir_attempt",
    "schedule_runs_schedule_planned",
    "schedule_runs_active",
)


def _build_v5_metadata() -> MetaData:
    """精确复刻 0.2.0 正式版（格式 v5）的完整表与索引定义，用于只读识别源库。"""
    m = MetaData()

    def col(name, kind=String, **kw):
        return Column(name, kind, **kw)

    def ref(name, target, **kw):
        return Column(name, String, ForeignKey(target), **kw)

    def tbl(name, *columns):
        return Table(name, m, col("id", primary_key=True), *columns)

    tbl(
        "schema_version",
        col("version", Integer, nullable=False),
        col("deployment_id", nullable=False),
    )
    tbl(
        "accounts",
        col("platform", nullable=False),
        col("reference", nullable=False, unique=True),
        col("display_name", nullable=False),
        col("status", nullable=False),
        col("concurrency_limit", Integer, nullable=False),
        col("remote_user_id"),
        col("credential_reference"),
        col("enabled", Boolean, nullable=False, server_default="1"),
        col("version", Integer, nullable=False, server_default="1"),
        CheckConstraint("concurrency_limit > 0"),
        UniqueConstraint("platform", "remote_user_id"),
        CheckConstraint("platform IN ('fake','bilibili')"),
        CheckConstraint(
            "platform != 'bilibili' OR (concurrency_limit <= 3 AND remote_user_id IS NOT NULL AND remote_user_id != '' AND remote_user_id NOT GLOB '*[^0-9]*' AND substr(remote_user_id,1,1) != '0' AND credential_reference IS NOT NULL)"
        ),
    )
    tbl(
        "account_blocks",
        ref("account_id", "accounts.id", nullable=False),
        col("reason", nullable=False),
        col("owner", nullable=False),
        col("created_at", Float, nullable=False),
        UniqueConstraint("account_id", "reason", "owner"),
    )
    v5_maint = tbl(
        "account_maintenance",
        ref("account_id", "accounts.id"),
        col("kind", nullable=False),
        col("status", nullable=False),
        col("generation", Integer, nullable=False),
        col("expected_mid"),
        col("old_credential_reference"),
        col("credential_reference"),
        col("execution", JSON, nullable=False),
        col("result", JSON),
        col("error"),
        col("created_at", Float, nullable=False),
        col("updated_at", Float, nullable=False),
        CheckConstraint("generation > 0"),
        CheckConstraint("kind IN ('login','renew','validate')"),
        CheckConstraint(
            "status IN ('WAITING','READY','STARTING','RUNNING','VERIFYING','SUCCEEDED','FAILED','UNCERTAIN')"
        ),
    )
    Index(
        "one_active_account_maintenance",
        v5_maint.c.account_id,
        unique=True,
        sqlite_where=v5_maint.c.status.in_(
            ["WAITING", "READY", "STARTING", "RUNNING", "VERIFYING", "UNCERTAIN"]
        ),
    )
    tbl("source_roots", col("directory", nullable=False, unique=True))
    tbl(
        "upload_works",
        ref("root_id", "source_roots.id", nullable=False),
        col("manifest", JSON, nullable=False),
        col("manifest_path"),
        col("config_version"),
        col("source", JSON),
        col("created_at", Float, nullable=False),
        col("updated_at", Float, nullable=False),
    )
    tbl(
        "upload_units",
        ref("work_id", "upload_works.id", nullable=False),
        col("logical_id", nullable=False),
        col("mode", nullable=False),
        col("snapshot", JSON, nullable=False),
        CheckConstraint("mode IN ('multipart','independent')"),
    )
    tbl(
        "assets",
        ref("work_id", "upload_works.id", nullable=False),
        ref("root_id", "source_roots.id", nullable=False),
        col("logical_id", nullable=False),
        col("relative_path", nullable=False),
        col("role", nullable=False),
        col("size", Integer, nullable=False),
        col("mtime_ns", Integer, nullable=False),
        CheckConstraint("size >= 0"),
    )
    tbl(
        "upload_unit_assets",
        ref("unit_id", "upload_units.id", nullable=False),
        ref("asset_id", "assets.id", nullable=False),
        col("position", Integer, nullable=False),
        UniqueConstraint("unit_id", "position"),
    )
    tbl(
        "upload_targets",
        ref("unit_id", "upload_units.id", nullable=False),
        ref("account_id", "accounts.id", nullable=False),
        col("platform", nullable=False),
        col("enabled", Boolean, nullable=False),
        col("options", JSON, nullable=False),
    )
    tbl(
        "submission_ledger",
        ref("work_id", "upload_works.id", nullable=False),
        col("unit_logical_id", nullable=False),
        col("mode", nullable=False),
        col("item_key", nullable=False),
        col("platform", nullable=False),
        ref("account_id", "accounts.id", nullable=False),
        ref("current_task_id", "tasks.id"),
        col("round", Integer, nullable=False),
        CheckConstraint("round >= 0"),
        UniqueConstraint(
            "work_id", "unit_logical_id", "mode", "item_key", "platform", "account_id"
        ),
    )
    tbl(
        "tasks",
        ref("work_id", "upload_works.id", nullable=False),
        ref("unit_id", "upload_units.id", nullable=False),
        ref("target_id", "upload_targets.id", nullable=False),
        ref("ledger_id", "submission_ledger.id", nullable=False),
        ref("account_id", "accounts.id", nullable=False),
        ref("previous_task_id", "tasks.id"),
        col("submission_round", Integer, nullable=False),
        col("status", nullable=False),
        col("version", Integer, nullable=False),
        col("snapshot", JSON, nullable=False),
        col("execution_type", nullable=False),
        col("scheduled_at", Float, nullable=False),
        col("max_lateness_seconds", Integer, nullable=False),
        col("retry_policy", JSON, nullable=False),
        col("attempt_count", Integer, nullable=False),
        col("next_attempt_at", Float, nullable=False),
        ref("current_attempt_id", "attempts.id"),
        col("fence", Integer, nullable=False),
        col("cancel_requested_at", Float),
        col("created_at", Float, nullable=False),
        col("updated_at", Float, nullable=False),
        col("completed_at", Float),
        UniqueConstraint("ledger_id", "submission_round"),
        CheckConstraint(
            "submission_round > 0 AND version > 0 AND attempt_count >= 0 AND fence >= 0 AND max_lateness_seconds >= 0"
        ),
        CheckConstraint("execution_type IN ('immediate','scheduled')"),
        CheckConstraint("status IN (" + ",".join(repr(x) for x in V5_TASK_STATES) + ")"),
    )
    tbl(
        "task_assets",
        ref("task_id", "tasks.id", nullable=False),
        ref("asset_id", "assets.id", nullable=False),
        col("position", Integer, nullable=False),
        col("role", nullable=False),
        col("video_id"),
        UniqueConstraint("task_id", "position"),
    )
    tbl(
        "workers",
        col("boot_id", nullable=False),
        col("pid", Integer, nullable=False),
        col("heartbeat_at", Float, nullable=False),
        col("status", nullable=False),
    )
    v5_attempts = tbl(
        "attempts",
        ref("task_id", "tasks.id", nullable=False),
        col("attempt_number", Integer, nullable=False),
        ref("worker_id", "workers.id", nullable=False),
        col("status", nullable=False),
        col("phase", nullable=False),
        col("execution_id", nullable=False, unique=True),
        col("fence", Integer, nullable=False),
        col("execution", JSON, nullable=False),
        col("permission_at", Float),
        col("handed_off_at", Float),
        col("exit_confirmed", Boolean, nullable=False),
        col("host_sequence", Integer, nullable=False),
        col("result", JSON),
        col("error"),
        col("recovery_owner"),
        col("recovery_generation", Integer, nullable=False),
        col("recovery_expires", Float),
        col("started_at", Float, nullable=False),
        col("heartbeat_at", Float, nullable=False),
        col("ended_at", Float),
        UniqueConstraint("task_id", "attempt_number"),
        CheckConstraint(
            "attempt_number > 0 AND fence > 0 AND host_sequence >= 0 AND recovery_generation >= 0"
        ),
        CheckConstraint("status IN (" + ",".join(repr(x) for x in V5_ATTEMPT_STATES) + ")"),
    )
    Index(
        "one_active_attempt",
        v5_attempts.c.task_id,
        unique=True,
        sqlite_where=v5_attempts.c.status.in_(["CREATED", "STARTING", "RUNNING"]),
    )
    tbl(
        "fencing_counters",
        col("scope", nullable=False),
        col("slot", Integer, nullable=False),
        col("generation", Integer, nullable=False),
        UniqueConstraint("scope", "slot"),
        CheckConstraint("generation > 0"),
    )
    tbl(
        "remote_queries",
        ref("account_id", "accounts.id", nullable=False),
        ref("task_id", "tasks.id", nullable=False),
        col("status", nullable=False),
        col("generation", Integer, nullable=False),
        col("execution", JSON, nullable=False),
        col("result", JSON),
        col("error"),
        col("started_at", Float, nullable=False),
        col("ended_at", Float),
        CheckConstraint("status IN ('STARTING','RUNNING','FINISHED','UNCERTAIN')"),
        CheckConstraint("generation > 0"),
        UniqueConstraint("task_id", "generation"),
    )
    v5_leases = tbl(
        "leases",
        col("scope", nullable=False),
        col("slot", Integer, nullable=False),
        ref("attempt_id", "attempts.id", nullable=False),
        col("generation", Integer, nullable=False),
        col("expires_at", Float, nullable=False),
        col("released_at", Float),
        CheckConstraint("slot >= 0 AND generation > 0"),
    )
    Index(
        "one_occupied_slot",
        v5_leases.c.scope,
        v5_leases.c.slot,
        unique=True,
        sqlite_where=v5_leases.c.released_at.is_(None),
    )
    tbl(
        "events",
        col("aggregate_id", nullable=False),
        col("sequence", Integer, nullable=False),
        ref("task_id", "tasks.id"),
        ref("attempt_id", "attempts.id"),
        col("type", nullable=False),
        col("payload", JSON, nullable=False),
        col("created_at", Float, nullable=False),
        UniqueConstraint("aggregate_id", "sequence"),
        CheckConstraint("sequence > 0"),
    )
    tbl(
        "outbox_events",
        ref("event_id", "events.id", nullable=False, unique=True),
        col("published_at", Float),
    )
    tbl(
        "receipts",
        ref("task_id", "tasks.id", nullable=False, unique=True),
        ref("attempt_id", "attempts.id", nullable=False),
        col("source", nullable=False),
        col("fake", Boolean, nullable=False),
        col("evidence", JSON, nullable=False),
        col("review_status", JSON),
        col("last_query_at", Float),
        col("query_started_at", Float),
        col("query_generation", Integer, nullable=False, server_default="0"),
        col("query_error"),
    )
    tbl(
        "collection_jobs",
        ref("task_id", "tasks.id", nullable=False, unique=True),
        ref("account_id", "accounts.id", nullable=False),
        col("name", nullable=False),
        col("state", nullable=False),
        col("aid", Integer),
        col("bvid"),
        col("season_id", Integer),
        col("match_count", Integer),
        col("add_sent", Boolean, nullable=False, server_default="0"),
        col("error"),
        col("owner"),
        col("due", Float, nullable=False),
    )
    tbl(
        "collection_creations",
        ref("account_id", "accounts.id", nullable=False),
        col("name", nullable=False),
        col("season_id", Integer),
        UniqueConstraint("account_id", "name"),
    )
    tbl(
        "resolutions",
        ref("task_id", "tasks.id", nullable=False),
        ref("attempt_id", "attempts.id", nullable=False),
        col("conclusion", nullable=False),
        col("reason", nullable=False),
        col("evidence_refs", JSON, nullable=False),
        col("source", nullable=False),
        col("created_at", Float, nullable=False),
    )
    tbl(
        "idempotency_keys",
        col("scope", nullable=False),
        col("key", nullable=False),
        col("request", nullable=False),
        col("http_status", Integer, nullable=False),
        col("response", JSON, nullable=False),
        UniqueConstraint("scope", "key"),
    )
    tbl(
        "schedules",
        col("version", Integer, nullable=False),
        col("enabled", Boolean, nullable=False),
        col("config", JSON, nullable=False),
        col("next_fire_at", Float),
        col("created_at", Float, nullable=False),
        CheckConstraint("version > 0"),
    )
    tbl(
        "schedule_versions",
        ref("schedule_id", "schedules.id", nullable=False),
        col("version", Integer, nullable=False),
        col("config", JSON, nullable=False),
        UniqueConstraint("schedule_id", "version"),
    )
    tbl(
        "schedule_runs",
        ref("schedule_id", "schedules.id", nullable=False),
        col("version", Integer, nullable=False),
        col("planned_at", Float, nullable=False),
        col("started_at", Float, nullable=False),
        col("first_missed_at", Float, nullable=False),
        col("merged_count", Integer, nullable=False),
        col("config", JSON, nullable=False),
        col("status", nullable=False),
        col("candidates", JSON),
        col("owner"),
        col("generation", Integer, nullable=False),
        col("expires_at", Float),
        col("error"),
        UniqueConstraint("schedule_id", "version", "planned_at"),
        CheckConstraint(
            "status IN ('PENDING','DISPATCHING','COMPLETED','COMPLETED_WITH_ERRORS','SKIPPED')"
        ),
    )
    tbl(
        "schedule_run_works",
        ref("run_id", "schedule_runs.id", nullable=False),
        col("directory", nullable=False),
        ref("work_id", "upload_works.id"),
        col("status", nullable=False),
        col("error", JSON),
        UniqueConstraint("run_id", "directory"),
    )
    tbl(
        "schedule_run_tasks",
        ref("run_id", "schedule_runs.id", nullable=False),
        ref("run_work_id", "schedule_run_works.id", nullable=False),
        ref("task_id", "tasks.id", nullable=False),
        col("created", Boolean, nullable=False),
        UniqueConstraint("run_work_id", "task_id"),
    )
    return m


def _build_v6_metadata() -> MetaData:
    """精确复刻 Schema v6（含 5 张已淘汰表、UUID 主键 leases、无 v7 二级索引）的完整定义，用于只读识别源库。"""
    m = MetaData()

    def col(name, kind=String, **kw):
        return Column(name, kind, **kw)

    def ref(name, target, **kw):
        return Column(name, String, ForeignKey(target), **kw)

    def tbl(name, *columns):
        return Table(name, m, col("id", primary_key=True), *columns)

    tbl(
        "schema_version",
        col("version", Integer, nullable=False),
        col("deployment_id", nullable=False),
    )
    tbl(
        "accounts",
        col("platform", nullable=False),
        col("reference", nullable=False, unique=True),
        col("display_name", nullable=False),
        col("concurrency_limit", Integer, nullable=False),
        col("remote_user_id"),
        col("credential_reference"),
        col("enabled", Boolean, nullable=False, server_default="1"),
        col("version", Integer, nullable=False, server_default="1"),
        col("preferences", JSON, nullable=False, default=dict, server_default="{}"),
        CheckConstraint("concurrency_limit > 0"),
        UniqueConstraint("platform", "remote_user_id"),
        CheckConstraint("platform IN ('fake','bilibili','baidu')"),
        CheckConstraint(
            "platform != 'bilibili' OR (concurrency_limit <= 3 AND remote_user_id IS NOT NULL AND remote_user_id != '' AND remote_user_id NOT GLOB '*[^0-9]*' AND substr(remote_user_id,1,1) != '0' AND credential_reference IS NOT NULL)"
        ),
        CheckConstraint(
            "platform != 'baidu' OR (concurrency_limit = 1 AND remote_user_id IS NOT NULL AND remote_user_id != '' AND remote_user_id NOT GLOB '*[^0-9]*' AND substr(remote_user_id,1,1) != '0' AND credential_reference IS NOT NULL)"
        ),
    )
    tbl(
        "account_blocks",
        ref("account_id", "accounts.id", nullable=False),
        col("reason", nullable=False),
        col("owner", nullable=False),
        col("created_at", Float, nullable=False),
        UniqueConstraint("account_id", "reason", "owner"),
    )
    v6_maint = tbl(
        "account_maintenance",
        ref("account_id", "accounts.id"),
        col("platform", nullable=False, default="bilibili", server_default="bilibili"),
        col("kind", nullable=False),
        col("status", nullable=False),
        col("generation", Integer, nullable=False),
        col("expected_mid"),
        col("old_credential_reference"),
        col("credential_reference"),
        col("execution", JSON, nullable=False),
        col("result", JSON),
        col("error"),
        col("created_at", Float, nullable=False),
        col("updated_at", Float, nullable=False),
        CheckConstraint("platform IN ('bilibili','baidu')"),
        CheckConstraint("generation > 0"),
        CheckConstraint("kind IN ('login','renew','validate')"),
        CheckConstraint(
            "status IN ('WAITING','READY','STARTING','RUNNING','VERIFYING','SUCCEEDED','FAILED','UNCERTAIN')"
        ),
    )
    Index(
        "one_active_account_maintenance",
        v6_maint.c.account_id,
        unique=True,
        sqlite_where=v6_maint.c.status.in_(
            ["WAITING", "READY", "STARTING", "RUNNING", "VERIFYING", "UNCERTAIN"]
        ),
    )
    tbl("source_roots", col("directory", nullable=False, unique=True))
    tbl(
        "upload_works",
        ref("root_id", "source_roots.id", nullable=False),
        col("manifest", JSON, nullable=False),
        col("manifest_path"),
        col("config_version"),
        col("source", JSON),
        col("created_at", Float, nullable=False),
        col("updated_at", Float, nullable=False),
    )
    tbl(
        "upload_drafts",
        col("work_id", nullable=False),
        ref("root_id", "source_roots.id", nullable=False),
        col("manifest_path", nullable=False),
        col("config_version", nullable=False),
        col("manifest", JSON, nullable=False),
        col("source", JSON),
        col("created_at", Float, nullable=False),
        col("updated_at", Float, nullable=False),
    )
    tbl(
        "upload_units",
        ref("work_id", "upload_works.id", nullable=False),
        col("logical_id", nullable=False),
        col("mode", nullable=False),
        col("snapshot", JSON, nullable=False),
        CheckConstraint("mode IN ('multipart','independent','file_set')"),
    )
    tbl(
        "assets",
        ref("work_id", "upload_works.id", nullable=False),
        ref("root_id", "source_roots.id", nullable=False),
        col("logical_id", nullable=False),
        col("relative_path", nullable=False),
        col("role", nullable=False),
        col("size", Integer, nullable=False),
        col("mtime_ns", Integer, nullable=False),
        CheckConstraint("size >= 0"),
    )
    tbl(
        "upload_unit_assets",
        ref("unit_id", "upload_units.id", nullable=False),
        ref("asset_id", "assets.id", nullable=False),
        col("position", Integer, nullable=False),
        UniqueConstraint("unit_id", "position"),
    )
    tbl(
        "upload_targets",
        ref("unit_id", "upload_units.id", nullable=False),
        ref("account_id", "accounts.id", nullable=False),
        col("platform", nullable=False),
        col("enabled", Boolean, nullable=False),
        col("options", JSON, nullable=False),
    )
    tbl(
        "directory_ledgers",
        ref("work_id", "upload_works.id", nullable=False),
        col("unit_logical_id", nullable=False),
        col("directory_logical_id", nullable=False),
        col("platform", nullable=False),
        ref("account_id", "accounts.id", nullable=False),
        ref("current_operation_id", "directory_operations.id"),
        col("round", Integer, nullable=False),
        CheckConstraint("round >= 0"),
        UniqueConstraint(
            "work_id", "unit_logical_id", "directory_logical_id", "platform", "account_id"
        ),
    )
    tbl(
        "directory_operations",
        ref("work_id", "upload_works.id", nullable=False),
        ref("unit_id", "upload_units.id", nullable=False),
        ref("target_id", "upload_targets.id", nullable=False),
        ref("ledger_id", "directory_ledgers.id", nullable=False),
        ref("account_id", "accounts.id", nullable=False),
        ref("parent_operation_id", "directory_operations.id"),
        ref("previous_operation_id", "directory_operations.id"),
        col("submission_round", Integer, nullable=False),
        col("logical_id", nullable=False),
        col("remote_path", nullable=False),
        col("status", nullable=False),
        col("result_source"),
        col("remote_fs_id"),
        col("blocked_reason"),
        col("version", Integer, nullable=False),
        col("snapshot", JSON, nullable=False),
        col("execution_type", nullable=False),
        col("scheduled_at", Float, nullable=False),
        col("max_lateness_seconds", Integer, nullable=False),
        col("retry_policy", JSON, nullable=False),
        col("attempt_count", Integer, nullable=False),
        col("next_attempt_at", Float, nullable=False),
        ref("current_attempt_id", "directory_attempts.id"),
        col("fence", Integer, nullable=False),
        col("cancel_requested_at", Float),
        col("evidence", JSON),
        col("last_observation", JSON),
        col("created_at", Float, nullable=False),
        col("updated_at", Float, nullable=False),
        col("completed_at", Float),
        UniqueConstraint("ledger_id", "submission_round"),
        CheckConstraint(
            "submission_round > 0 AND version > 0 AND attempt_count >= 0 AND fence >= 0 AND max_lateness_seconds >= 0"
        ),
        CheckConstraint("execution_type IN ('immediate','scheduled')"),
        CheckConstraint(
            "result_source IS NULL OR result_source IN ('created','already_exists_dir','manual')"
        ),
        CheckConstraint("status IN (" + ",".join(repr(x) for x in V6_DIRECTORY_STATES) + ")"),
    )
    tbl(
        "submission_ledger",
        ref("work_id", "upload_works.id", nullable=False),
        col("unit_logical_id", nullable=False),
        col("mode", nullable=False),
        col("item_key", nullable=False),
        col("platform", nullable=False),
        ref("account_id", "accounts.id", nullable=False),
        ref("current_task_id", "tasks.id"),
        col("round", Integer, nullable=False),
        CheckConstraint("round >= 0"),
        UniqueConstraint(
            "work_id", "unit_logical_id", "mode", "item_key", "platform", "account_id"
        ),
    )
    tbl(
        "tasks",
        ref("work_id", "upload_works.id", nullable=False),
        ref("unit_id", "upload_units.id", nullable=False),
        ref("target_id", "upload_targets.id", nullable=False),
        ref("ledger_id", "submission_ledger.id", nullable=False),
        ref("account_id", "accounts.id", nullable=False),
        ref("previous_task_id", "tasks.id"),
        ref("parent_directory_operation_id", "directory_operations.id"),
        col("submission_round", Integer, nullable=False),
        col("status", nullable=False),
        col("version", Integer, nullable=False),
        col("snapshot", JSON, nullable=False),
        col("execution_type", nullable=False),
        col("scheduled_at", Float, nullable=False),
        col("max_lateness_seconds", Integer, nullable=False),
        col("retry_policy", JSON, nullable=False),
        col("attempt_count", Integer, nullable=False),
        col("next_attempt_at", Float, nullable=False),
        ref("current_attempt_id", "attempts.id"),
        col("fence", Integer, nullable=False),
        col("cancel_requested_at", Float),
        col("created_at", Float, nullable=False),
        col("updated_at", Float, nullable=False),
        col("completed_at", Float),
        UniqueConstraint("ledger_id", "submission_round"),
        CheckConstraint(
            "submission_round > 0 AND version > 0 AND attempt_count >= 0 AND fence >= 0 AND max_lateness_seconds >= 0"
        ),
        CheckConstraint("execution_type IN ('immediate','scheduled')"),
        CheckConstraint("status IN (" + ",".join(repr(x) for x in V6_TASK_STATES) + ")"),
    )
    tbl(
        "task_assets",
        ref("task_id", "tasks.id", nullable=False),
        ref("asset_id", "assets.id", nullable=False),
        col("position", Integer, nullable=False),
        col("role", nullable=False),
        col("video_id"),
        UniqueConstraint("task_id", "position"),
    )
    tbl(
        "submission_batches",
        ref("work_id", "upload_works.id", nullable=False),
        ref("root_id", "source_roots.id", nullable=False),
        col("config_version"),
        col("manifest_snapshot", JSON, nullable=False),
        col("source", JSON),
        col("kind", nullable=False),
        col("execution_type", nullable=False),
        col("created_at", Float, nullable=False),
        CheckConstraint("kind IN ('video','file_set','mixed')"),
        CheckConstraint("execution_type IN ('immediate','scheduled')"),
    )
    tbl(
        "batch_members",
        ref("batch_id", "submission_batches.id", nullable=False),
        col("member_kind", nullable=False),
        ref("task_id", "tasks.id"),
        ref("directory_operation_id", "directory_operations.id"),
        col("ownership", nullable=False),
        col("position", Integer, nullable=False),
        UniqueConstraint("batch_id", "position"),
        CheckConstraint("member_kind IN ('task','directory_operation')"),
        CheckConstraint("ownership IN ('owned','referenced_terminal')"),
        CheckConstraint(
            "(member_kind = 'task' AND task_id IS NOT NULL AND directory_operation_id IS NULL) "
            "OR (member_kind = 'directory_operation' AND directory_operation_id IS NOT NULL AND task_id IS NULL)"
        ),
    )
    tbl(
        "workers",
        col("boot_id", nullable=False),
        col("pid", Integer, nullable=False),
        col("heartbeat_at", Float, nullable=False),
        col("status", nullable=False),
    )
    v6_attempts = tbl(
        "attempts",
        ref("task_id", "tasks.id", nullable=False),
        col("attempt_number", Integer, nullable=False),
        ref("worker_id", "workers.id", nullable=False),
        col("status", nullable=False),
        col("phase", nullable=False),
        col("execution_id", nullable=False, unique=True),
        col("fence", Integer, nullable=False),
        col("execution", JSON, nullable=False),
        col("permission_at", Float),
        col("handed_off_at", Float),
        col("exit_confirmed", Boolean, nullable=False),
        col("host_sequence", Integer, nullable=False),
        col("result", JSON),
        col("error"),
        col("recovery_owner"),
        col("recovery_generation", Integer, nullable=False),
        col("recovery_expires", Float),
        col("started_at", Float, nullable=False),
        col("heartbeat_at", Float, nullable=False),
        col("ended_at", Float),
        UniqueConstraint("task_id", "attempt_number"),
        CheckConstraint(
            "attempt_number > 0 AND fence > 0 AND host_sequence >= 0 AND recovery_generation >= 0"
        ),
        CheckConstraint("status IN (" + ",".join(repr(x) for x in V6_ATTEMPT_STATES) + ")"),
    )
    Index(
        "one_active_attempt",
        v6_attempts.c.task_id,
        unique=True,
        sqlite_where=v6_attempts.c.status.in_(["CREATED", "STARTING", "RUNNING"]),
    )
    v6_dir_attempts = tbl(
        "directory_attempts",
        ref("operation_id", "directory_operations.id", nullable=False),
        col("attempt_number", Integer, nullable=False),
        ref("worker_id", "workers.id", nullable=False),
        col("status", nullable=False),
        col("phase", nullable=False),
        col("execution_id", nullable=False, unique=True),
        col("fence", Integer, nullable=False),
        col("execution", JSON, nullable=False),
        col("permission_at", Float),
        col("exit_confirmed", Boolean, nullable=False),
        col("host_sequence", Integer, nullable=False),
        col("result", JSON),
        col("error"),
        col("recovery_owner"),
        col("recovery_generation", Integer, nullable=False),
        col("recovery_expires", Float),
        col("started_at", Float, nullable=False),
        col("heartbeat_at", Float, nullable=False),
        col("ended_at", Float),
        UniqueConstraint("operation_id", "attempt_number"),
        CheckConstraint(
            "attempt_number > 0 AND fence > 0 AND host_sequence >= 0 AND recovery_generation >= 0"
        ),
        CheckConstraint("status IN (" + ",".join(repr(x) for x in V6_ATTEMPT_STATES) + ")"),
    )
    Index(
        "one_active_directory_attempt",
        v6_dir_attempts.c.operation_id,
        unique=True,
        sqlite_where=v6_dir_attempts.c.status.in_(["CREATED", "STARTING", "RUNNING"]),
    )
    v6_engine_ops = tbl(
        "engine_operations",
        col("platform", nullable=False),
        col("owner_kind", nullable=False),
        ref("task_id", "tasks.id"),
        ref("directory_operation_id", "directory_operations.id"),
        col("submission_round", Integer, nullable=False),
        ref("account_id", "accounts.id", nullable=False),
        col("remote_user_id", nullable=False),
        col("input_digest", nullable=False),
        col("frozen_input", JSON, nullable=False),
        col("engine_build_id"),
        col("checkpoint_ref"),
        col("accepted_at", Float),
        col("finalize_intent", JSON),
        col("created_at", Float, nullable=False),
        col("updated_at", Float, nullable=False),
        CheckConstraint("platform IN ('baidu','bilibili','fake')"),
        CheckConstraint("owner_kind IN ('task','directory_operation')"),
        CheckConstraint("submission_round > 0"),
        CheckConstraint(
            "(owner_kind = 'task' AND task_id IS NOT NULL AND directory_operation_id IS NULL) "
            "OR (owner_kind = 'directory_operation' AND directory_operation_id IS NOT NULL AND task_id IS NULL)"
        ),
    )
    Index(
        "one_engine_op_per_task_round",
        v6_engine_ops.c.task_id,
        v6_engine_ops.c.submission_round,
        unique=True,
        sqlite_where=v6_engine_ops.c.task_id.is_not(None),
    )
    Index(
        "one_engine_op_per_dir_round",
        v6_engine_ops.c.directory_operation_id,
        v6_engine_ops.c.submission_round,
        unique=True,
        sqlite_where=v6_engine_ops.c.directory_operation_id.is_not(None),
    )
    tbl(
        "fencing_counters",
        col("scope", nullable=False),
        col("slot", Integer, nullable=False),
        col("generation", Integer, nullable=False),
        UniqueConstraint("scope", "slot"),
        CheckConstraint("generation > 0"),
    )
    v6_rq = tbl(
        "remote_queries",
        ref("account_id", "accounts.id", nullable=False),
        ref("task_id", "tasks.id"),
        ref("directory_operation_id", "directory_operations.id"),
        col("status", nullable=False),
        col("generation", Integer, nullable=False),
        col("execution", JSON, nullable=False),
        col("result", JSON),
        col("error"),
        col("started_at", Float, nullable=False),
        col("ended_at", Float),
        CheckConstraint("status IN ('STARTING','RUNNING','FINISHED','UNCERTAIN')"),
        CheckConstraint("generation > 0"),
        CheckConstraint(
            "(task_id IS NOT NULL AND directory_operation_id IS NULL) "
            "OR (directory_operation_id IS NOT NULL AND task_id IS NULL)"
        ),
    )
    Index(
        "one_task_remote_query_gen",
        v6_rq.c.task_id,
        v6_rq.c.generation,
        unique=True,
        sqlite_where=v6_rq.c.task_id.is_not(None),
    )
    Index(
        "one_dir_remote_query_gen",
        v6_rq.c.directory_operation_id,
        v6_rq.c.generation,
        unique=True,
        sqlite_where=v6_rq.c.directory_operation_id.is_not(None),
    )
    v6_leases = tbl(
        "leases",
        col("scope", nullable=False),
        col("slot", Integer, nullable=False),
        col("owner_kind", nullable=False, default="task", server_default="task"),
        ref("attempt_id", "attempts.id"),
        ref("directory_attempt_id", "directory_attempts.id"),
        col("generation", Integer, nullable=False),
        col("expires_at", Float, nullable=False),
        col("released_at", Float),
        CheckConstraint("slot >= 0 AND generation > 0"),
        CheckConstraint("owner_kind IN ('task','directory_operation')"),
        CheckConstraint(
            "(owner_kind = 'task' AND attempt_id IS NOT NULL AND directory_attempt_id IS NULL) "
            "OR (owner_kind = 'directory_operation' AND directory_attempt_id IS NOT NULL AND attempt_id IS NULL)"
        ),
    )
    Index(
        "one_occupied_slot",
        v6_leases.c.scope,
        v6_leases.c.slot,
        unique=True,
        sqlite_where=v6_leases.c.released_at.is_(None),
    )
    tbl(
        "events",
        col("aggregate_id", nullable=False),
        col("sequence", Integer, nullable=False),
        ref("task_id", "tasks.id"),
        ref("attempt_id", "attempts.id"),
        ref("directory_operation_id", "directory_operations.id"),
        ref("directory_attempt_id", "directory_attempts.id"),
        col("type", nullable=False),
        col("payload", JSON, nullable=False),
        col("created_at", Float, nullable=False),
        UniqueConstraint("aggregate_id", "sequence"),
        CheckConstraint("sequence > 0"),
    )
    tbl(
        "outbox_events",
        ref("event_id", "events.id", nullable=False, unique=True),
        col("published_at", Float),
    )
    tbl(
        "receipts",
        ref("task_id", "tasks.id", nullable=False, unique=True),
        ref("attempt_id", "attempts.id", nullable=False),
        col("source", nullable=False),
        col("fake", Boolean, nullable=False),
        col("evidence", JSON, nullable=False),
        col("review_status", JSON),
        col("last_query_at", Float),
        col("query_started_at", Float),
        col("query_generation", Integer, nullable=False, server_default="0"),
        col("query_error"),
    )
    tbl(
        "collection_jobs",
        ref("task_id", "tasks.id", nullable=False, unique=True),
        ref("account_id", "accounts.id", nullable=False),
        col("name", nullable=False),
        col("state", nullable=False),
        col("aid", Integer),
        col("bvid"),
        col("season_id", Integer),
        col("match_count", Integer),
        col("add_sent", Boolean, nullable=False, server_default="0"),
        col("error"),
        col("owner"),
        col("due", Float, nullable=False),
    )
    tbl(
        "collection_creations",
        ref("account_id", "accounts.id", nullable=False),
        col("name", nullable=False),
        col("season_id", Integer),
        UniqueConstraint("account_id", "name"),
    )
    tbl(
        "resolutions",
        ref("task_id", "tasks.id"),
        ref("attempt_id", "attempts.id"),
        ref("directory_operation_id", "directory_operations.id"),
        ref("directory_attempt_id", "directory_attempts.id"),
        col("conclusion", nullable=False),
        col("reason", nullable=False),
        col("evidence_refs", JSON, nullable=False),
        col("source", nullable=False),
        col("created_at", Float, nullable=False),
        CheckConstraint(
            "(task_id IS NOT NULL AND attempt_id IS NOT NULL AND directory_operation_id IS NULL AND directory_attempt_id IS NULL) "
            "OR (directory_operation_id IS NOT NULL AND directory_attempt_id IS NOT NULL AND task_id IS NULL AND attempt_id IS NULL)"
        ),
    )
    tbl(
        "idempotency_keys",
        col("scope", nullable=False),
        col("key", nullable=False),
        col("request", nullable=False),
        col("http_status", Integer, nullable=False),
        col("response", JSON, nullable=False),
        UniqueConstraint("scope", "key"),
    )
    tbl(
        "schedules",
        col("version", Integer, nullable=False),
        col("enabled", Boolean, nullable=False),
        col("config", JSON, nullable=False),
        col("next_fire_at", Float),
        col("created_at", Float, nullable=False),
        CheckConstraint("version > 0"),
    )
    tbl(
        "schedule_versions",
        ref("schedule_id", "schedules.id", nullable=False),
        col("version", Integer, nullable=False),
        col("config", JSON, nullable=False),
        UniqueConstraint("schedule_id", "version"),
    )
    tbl(
        "schedule_runs",
        ref("schedule_id", "schedules.id", nullable=False),
        col("version", Integer, nullable=False),
        col("planned_at", Float, nullable=False),
        col("started_at", Float, nullable=False),
        col("first_missed_at", Float, nullable=False),
        col("merged_count", Integer, nullable=False),
        col("config", JSON, nullable=False),
        col("status", nullable=False),
        col("candidates", JSON),
        col("owner"),
        col("generation", Integer, nullable=False),
        col("expires_at", Float),
        col("error"),
        UniqueConstraint("schedule_id", "version", "planned_at"),
        CheckConstraint(
            "status IN ('PENDING','DISPATCHING','COMPLETED','COMPLETED_WITH_ERRORS','SKIPPED')"
        ),
    )
    tbl(
        "schedule_run_works",
        ref("run_id", "schedule_runs.id", nullable=False),
        col("directory", nullable=False),
        ref("work_id", "upload_works.id"),
        col("status", nullable=False),
        col("error", JSON),
        UniqueConstraint("run_id", "directory"),
    )
    tbl(
        "schedule_run_tasks",
        ref("run_id", "schedule_runs.id", nullable=False),
        ref("run_work_id", "schedule_run_works.id", nullable=False),
        ref("task_id", "tasks.id", nullable=False),
        col("created", Boolean, nullable=False),
        UniqueConstraint("run_work_id", "task_id"),
    )
    tbl(
        "schedule_run_directory_operations",
        ref("run_id", "schedule_runs.id", nullable=False),
        ref("run_work_id", "schedule_run_works.id", nullable=False),
        ref("directory_operation_id", "directory_operations.id", nullable=False),
        col("created", Boolean, nullable=False),
        UniqueConstraint("run_work_id", "directory_operation_id"),
    )
    return m


def _build_v7_metadata() -> MetaData:
    """精确复刻 Schema v7（含整数主键 leases 与 17 个热点索引、尚未纳入 gdrive 平台约束）的完整定义，用于只读识别源库。"""
    m = MetaData()

    def col(name, kind=String, **kw):
        return Column(name, kind, **kw)

    def ref(name, target, **kw):
        return Column(name, String, ForeignKey(target), **kw)

    def tbl(name, *columns):
        return Table(name, m, col("id", primary_key=True), *columns)

    tbl(
        "schema_version",
        col("version", Integer, nullable=False),
        col("deployment_id", nullable=False),
    )
    tbl(
        "accounts",
        col("platform", nullable=False),
        col("reference", nullable=False, unique=True),
        col("display_name", nullable=False),
        col("concurrency_limit", Integer, nullable=False),
        col("remote_user_id"),
        col("credential_reference"),
        col("enabled", Boolean, nullable=False, server_default="1"),
        col("version", Integer, nullable=False, server_default="1"),
        col("preferences", JSON, nullable=False, default=dict, server_default="{}"),
        CheckConstraint("concurrency_limit > 0"),
        UniqueConstraint("platform", "remote_user_id"),
        CheckConstraint("platform IN ('fake','bilibili','baidu')"),
        CheckConstraint(
            "platform != 'bilibili' OR (concurrency_limit <= 3 AND remote_user_id IS NOT NULL AND remote_user_id != '' AND remote_user_id NOT GLOB '*[^0-9]*' AND substr(remote_user_id,1,1) != '0' AND credential_reference IS NOT NULL)"
        ),
        CheckConstraint(
            "platform != 'baidu' OR (concurrency_limit = 1 AND remote_user_id IS NOT NULL AND remote_user_id != '' AND remote_user_id NOT GLOB '*[^0-9]*' AND substr(remote_user_id,1,1) != '0' AND credential_reference IS NOT NULL)"
        ),
    )
    tbl(
        "account_blocks",
        ref("account_id", "accounts.id", nullable=False),
        col("reason", nullable=False),
        col("owner", nullable=False),
        col("created_at", Float, nullable=False),
        UniqueConstraint("account_id", "reason", "owner"),
    )
    v7_maint = tbl(
        "account_maintenance",
        ref("account_id", "accounts.id"),
        col("platform", nullable=False, default="bilibili", server_default="bilibili"),
        col("kind", nullable=False),
        col("status", nullable=False),
        col("generation", Integer, nullable=False),
        col("expected_mid"),
        col("old_credential_reference"),
        col("credential_reference"),
        col("execution", JSON, nullable=False),
        col("result", JSON),
        col("error"),
        col("created_at", Float, nullable=False),
        col("updated_at", Float, nullable=False),
        CheckConstraint("platform IN ('bilibili','baidu')"),
        CheckConstraint("generation > 0"),
        CheckConstraint("kind IN ('login','renew','validate')"),
        CheckConstraint(
            "status IN ('WAITING','READY','STARTING','RUNNING','VERIFYING','SUCCEEDED','FAILED','UNCERTAIN')"
        ),
    )
    Index(
        "one_active_account_maintenance",
        v7_maint.c.account_id,
        unique=True,
        sqlite_where=v7_maint.c.status.in_(
            ["WAITING", "READY", "STARTING", "RUNNING", "VERIFYING", "UNCERTAIN"]
        ),
    )
    tbl("source_roots", col("directory", nullable=False, unique=True))
    v7_works = tbl(
        "upload_works",
        ref("root_id", "source_roots.id", nullable=False),
        col("manifest", JSON, nullable=False),
        col("manifest_path"),
        col("config_version"),
        col("source", JSON),
        col("created_at", Float, nullable=False),
        col("updated_at", Float, nullable=False),
    )
    Index("upload_works_created_id", v7_works.c.created_at, v7_works.c.id)
    tbl(
        "upload_units",
        ref("work_id", "upload_works.id", nullable=False),
        col("logical_id", nullable=False),
        col("mode", nullable=False),
        col("snapshot", JSON, nullable=False),
        CheckConstraint("mode IN ('multipart','independent','file_set')"),
    )
    tbl(
        "upload_targets",
        ref("unit_id", "upload_units.id", nullable=False),
        ref("account_id", "accounts.id", nullable=False),
        col("platform", nullable=False),
        col("enabled", Boolean, nullable=False),
        col("options", JSON, nullable=False),
    )
    tbl(
        "directory_ledgers",
        ref("work_id", "upload_works.id", nullable=False),
        col("unit_logical_id", nullable=False),
        col("directory_logical_id", nullable=False),
        col("platform", nullable=False),
        ref("account_id", "accounts.id", nullable=False),
        ref("current_operation_id", "directory_operations.id"),
        col("round", Integer, nullable=False),
        CheckConstraint("round >= 0"),
        UniqueConstraint(
            "work_id", "unit_logical_id", "directory_logical_id", "platform", "account_id"
        ),
    )
    v7_dir_ops = tbl(
        "directory_operations",
        ref("work_id", "upload_works.id", nullable=False),
        ref("unit_id", "upload_units.id", nullable=False),
        ref("target_id", "upload_targets.id", nullable=False),
        ref("ledger_id", "directory_ledgers.id", nullable=False),
        ref("account_id", "accounts.id", nullable=False),
        ref("parent_operation_id", "directory_operations.id"),
        ref("previous_operation_id", "directory_operations.id"),
        col("submission_round", Integer, nullable=False),
        col("logical_id", nullable=False),
        col("remote_path", nullable=False),
        col("status", nullable=False),
        col("result_source"),
        col("remote_fs_id"),
        col("blocked_reason"),
        col("version", Integer, nullable=False),
        col("snapshot", JSON, nullable=False),
        col("execution_type", nullable=False),
        col("scheduled_at", Float, nullable=False),
        col("max_lateness_seconds", Integer, nullable=False),
        col("retry_policy", JSON, nullable=False),
        col("attempt_count", Integer, nullable=False),
        col("next_attempt_at", Float, nullable=False),
        ref("current_attempt_id", "directory_attempts.id"),
        col("fence", Integer, nullable=False),
        col("cancel_requested_at", Float),
        col("evidence", JSON),
        col("last_observation", JSON),
        col("created_at", Float, nullable=False),
        col("updated_at", Float, nullable=False),
        col("completed_at", Float),
        UniqueConstraint("ledger_id", "submission_round"),
        CheckConstraint(
            "submission_round > 0 AND version > 0 AND attempt_count >= 0 AND fence >= 0 AND max_lateness_seconds >= 0"
        ),
        CheckConstraint("execution_type IN ('immediate','scheduled')"),
        CheckConstraint(
            "result_source IS NULL OR result_source IN ('created','already_exists_dir','manual')"
        ),
        CheckConstraint("status IN (" + ",".join(repr(x) for x in V6_DIRECTORY_STATES) + ")"),
    )
    Index(
        "dir_ops_claim_due",
        v7_dir_ops.c.next_attempt_at,
        v7_dir_ops.c.created_at,
        v7_dir_ops.c.id,
        sqlite_where=v7_dir_ops.c.status.in_(["QUEUED", "RETRY_WAIT"]),
    )
    Index(
        "dir_ops_waiting_parent",
        v7_dir_ops.c.parent_operation_id,
        sqlite_where=(v7_dir_ops.c.status == "WAITING_DEPENDENCY")
        & v7_dir_ops.c.parent_operation_id.is_not(None),
    )
    Index("dir_ops_work_id", v7_dir_ops.c.work_id, v7_dir_ops.c.id)
    tbl(
        "submission_ledger",
        ref("work_id", "upload_works.id", nullable=False),
        col("unit_logical_id", nullable=False),
        col("mode", nullable=False),
        col("item_key", nullable=False),
        col("platform", nullable=False),
        ref("account_id", "accounts.id", nullable=False),
        ref("current_task_id", "tasks.id"),
        col("round", Integer, nullable=False),
        CheckConstraint("round >= 0"),
        UniqueConstraint(
            "work_id", "unit_logical_id", "mode", "item_key", "platform", "account_id"
        ),
    )
    v7_tasks = tbl(
        "tasks",
        ref("work_id", "upload_works.id", nullable=False),
        ref("unit_id", "upload_units.id", nullable=False),
        ref("target_id", "upload_targets.id", nullable=False),
        ref("ledger_id", "submission_ledger.id", nullable=False),
        ref("account_id", "accounts.id", nullable=False),
        ref("previous_task_id", "tasks.id"),
        ref("parent_directory_operation_id", "directory_operations.id"),
        col("submission_round", Integer, nullable=False),
        col("status", nullable=False),
        col("version", Integer, nullable=False),
        col("snapshot", JSON, nullable=False),
        col("execution_type", nullable=False),
        col("scheduled_at", Float, nullable=False),
        col("max_lateness_seconds", Integer, nullable=False),
        col("retry_policy", JSON, nullable=False),
        col("attempt_count", Integer, nullable=False),
        col("next_attempt_at", Float, nullable=False),
        ref("current_attempt_id", "attempts.id"),
        col("fence", Integer, nullable=False),
        col("cancel_requested_at", Float),
        col("created_at", Float, nullable=False),
        col("updated_at", Float, nullable=False),
        col("completed_at", Float),
        UniqueConstraint("ledger_id", "submission_round"),
        CheckConstraint(
            "submission_round > 0 AND version > 0 AND attempt_count >= 0 AND fence >= 0 AND max_lateness_seconds >= 0"
        ),
        CheckConstraint("execution_type IN ('immediate','scheduled')"),
        CheckConstraint("status IN (" + ",".join(repr(x) for x in V6_TASK_STATES) + ")"),
    )
    Index(
        "tasks_claim_due",
        v7_tasks.c.next_attempt_at,
        v7_tasks.c.created_at,
        v7_tasks.c.id,
        sqlite_where=v7_tasks.c.status.in_(["QUEUED", "RETRY_WAIT"]),
    )
    Index(
        "tasks_waiting_parent",
        v7_tasks.c.parent_directory_operation_id,
        sqlite_where=(v7_tasks.c.status == "WAITING_DEPENDENCY")
        & v7_tasks.c.parent_directory_operation_id.is_not(None),
    )
    Index("tasks_created_id", v7_tasks.c.created_at, v7_tasks.c.id)
    Index("tasks_work_id", v7_tasks.c.work_id, v7_tasks.c.id)
    Index("tasks_status_created", v7_tasks.c.status, v7_tasks.c.created_at, v7_tasks.c.id)
    Index("tasks_account_created", v7_tasks.c.account_id, v7_tasks.c.created_at, v7_tasks.c.id)
    Index(
        "tasks_incidents_updated",
        v7_tasks.c.updated_at,
        sqlite_where=v7_tasks.c.status.in_(["FAILED", "UNCERTAIN", "EXPIRED"]),
    )
    v7_batches = tbl(
        "submission_batches",
        ref("work_id", "upload_works.id", nullable=False),
        ref("root_id", "source_roots.id", nullable=False),
        col("config_version"),
        col("manifest_snapshot", JSON, nullable=False),
        col("source", JSON),
        col("kind", nullable=False),
        col("execution_type", nullable=False),
        col("created_at", Float, nullable=False),
        CheckConstraint("kind IN ('video','file_set','mixed')"),
        CheckConstraint("execution_type IN ('immediate','scheduled')"),
    )
    Index(
        "submission_batches_created_id",
        v7_batches.c.created_at,
        v7_batches.c.id,
    )
    Index(
        "submission_batches_reuse",
        v7_batches.c.work_id,
        v7_batches.c.root_id,
        v7_batches.c.execution_type,
        v7_batches.c.config_version,
        v7_batches.c.created_at,
    )
    tbl(
        "batch_members",
        ref("batch_id", "submission_batches.id", nullable=False),
        col("member_kind", nullable=False),
        ref("task_id", "tasks.id"),
        ref("directory_operation_id", "directory_operations.id"),
        col("ownership", nullable=False),
        col("position", Integer, nullable=False),
        UniqueConstraint("batch_id", "position"),
        CheckConstraint("member_kind IN ('task','directory_operation')"),
        CheckConstraint("ownership IN ('owned','referenced_terminal')"),
        CheckConstraint(
            "(member_kind = 'task' AND task_id IS NOT NULL AND directory_operation_id IS NULL) "
            "OR (member_kind = 'directory_operation' AND directory_operation_id IS NOT NULL AND task_id IS NULL)"
        ),
    )
    tbl(
        "workers",
        col("boot_id", nullable=False),
        col("pid", Integer, nullable=False),
        col("heartbeat_at", Float, nullable=False),
        col("status", nullable=False),
    )
    v7_attempts = tbl(
        "attempts",
        ref("task_id", "tasks.id", nullable=False),
        col("attempt_number", Integer, nullable=False),
        ref("worker_id", "workers.id", nullable=False),
        col("status", nullable=False),
        col("phase", nullable=False),
        col("execution_id", nullable=False, unique=True),
        col("fence", Integer, nullable=False),
        col("execution", JSON, nullable=False),
        col("permission_at", Float),
        col("handed_off_at", Float),
        col("exit_confirmed", Boolean, nullable=False),
        col("host_sequence", Integer, nullable=False),
        col("result", JSON),
        col("error"),
        col("recovery_owner"),
        col("recovery_generation", Integer, nullable=False),
        col("recovery_expires", Float),
        col("started_at", Float, nullable=False),
        col("heartbeat_at", Float, nullable=False),
        col("ended_at", Float),
        UniqueConstraint("task_id", "attempt_number"),
        CheckConstraint(
            "attempt_number > 0 AND fence > 0 AND host_sequence >= 0 AND recovery_generation >= 0"
        ),
        CheckConstraint("status IN (" + ",".join(repr(x) for x in V6_ATTEMPT_STATES) + ")"),
    )
    Index(
        "one_active_attempt",
        v7_attempts.c.task_id,
        unique=True,
        sqlite_where=v7_attempts.c.status.in_(["CREATED", "STARTING", "RUNNING"]),
    )
    v7_dir_attempts = tbl(
        "directory_attempts",
        ref("operation_id", "directory_operations.id", nullable=False),
        col("attempt_number", Integer, nullable=False),
        ref("worker_id", "workers.id", nullable=False),
        col("status", nullable=False),
        col("phase", nullable=False),
        col("execution_id", nullable=False, unique=True),
        col("fence", Integer, nullable=False),
        col("execution", JSON, nullable=False),
        col("permission_at", Float),
        col("exit_confirmed", Boolean, nullable=False),
        col("host_sequence", Integer, nullable=False),
        col("result", JSON),
        col("error"),
        col("recovery_owner"),
        col("recovery_generation", Integer, nullable=False),
        col("recovery_expires", Float),
        col("started_at", Float, nullable=False),
        col("heartbeat_at", Float, nullable=False),
        col("ended_at", Float),
        UniqueConstraint("operation_id", "attempt_number"),
        CheckConstraint(
            "attempt_number > 0 AND fence > 0 AND host_sequence >= 0 AND recovery_generation >= 0"
        ),
        CheckConstraint("status IN (" + ",".join(repr(x) for x in V6_ATTEMPT_STATES) + ")"),
    )
    Index(
        "one_active_directory_attempt",
        v7_dir_attempts.c.operation_id,
        unique=True,
        sqlite_where=v7_dir_attempts.c.status.in_(["CREATED", "STARTING", "RUNNING"]),
    )
    v7_engine_ops = tbl(
        "engine_operations",
        col("platform", nullable=False),
        col("owner_kind", nullable=False),
        ref("task_id", "tasks.id"),
        ref("directory_operation_id", "directory_operations.id"),
        col("submission_round", Integer, nullable=False),
        ref("account_id", "accounts.id", nullable=False),
        col("remote_user_id", nullable=False),
        col("input_digest", nullable=False),
        col("frozen_input", JSON, nullable=False),
        col("engine_build_id"),
        col("checkpoint_ref"),
        col("accepted_at", Float),
        col("finalize_intent", JSON),
        col("created_at", Float, nullable=False),
        col("updated_at", Float, nullable=False),
        CheckConstraint("platform IN ('baidu','bilibili','fake')"),
        CheckConstraint("owner_kind IN ('task','directory_operation')"),
        CheckConstraint("submission_round > 0"),
        CheckConstraint(
            "(owner_kind = 'task' AND task_id IS NOT NULL AND directory_operation_id IS NULL) "
            "OR (owner_kind = 'directory_operation' AND directory_operation_id IS NOT NULL AND task_id IS NULL)"
        ),
    )
    Index(
        "one_engine_op_per_task_round",
        v7_engine_ops.c.task_id,
        v7_engine_ops.c.submission_round,
        unique=True,
        sqlite_where=v7_engine_ops.c.task_id.is_not(None),
    )
    Index(
        "one_engine_op_per_dir_round",
        v7_engine_ops.c.directory_operation_id,
        v7_engine_ops.c.submission_round,
        unique=True,
        sqlite_where=v7_engine_ops.c.directory_operation_id.is_not(None),
    )
    tbl(
        "fencing_counters",
        col("scope", nullable=False),
        col("slot", Integer, nullable=False),
        col("generation", Integer, nullable=False),
        UniqueConstraint("scope", "slot"),
        CheckConstraint("generation > 0"),
    )
    v7_rq = tbl(
        "remote_queries",
        ref("account_id", "accounts.id", nullable=False),
        ref("task_id", "tasks.id"),
        ref("directory_operation_id", "directory_operations.id"),
        col("status", nullable=False),
        col("generation", Integer, nullable=False),
        col("execution", JSON, nullable=False),
        col("result", JSON),
        col("error"),
        col("started_at", Float, nullable=False),
        col("ended_at", Float),
        CheckConstraint("status IN ('STARTING','RUNNING','FINISHED','UNCERTAIN')"),
        CheckConstraint("generation > 0"),
        CheckConstraint(
            "(task_id IS NOT NULL AND directory_operation_id IS NULL) "
            "OR (directory_operation_id IS NOT NULL AND task_id IS NULL)"
        ),
    )
    Index(
        "one_task_remote_query_gen",
        v7_rq.c.task_id,
        v7_rq.c.generation,
        unique=True,
        sqlite_where=v7_rq.c.task_id.is_not(None),
    )
    Index(
        "one_dir_remote_query_gen",
        v7_rq.c.directory_operation_id,
        v7_rq.c.generation,
        unique=True,
        sqlite_where=v7_rq.c.directory_operation_id.is_not(None),
    )
    v7_leases = Table(
        "leases",
        m,
        col("id", Integer, primary_key=True),
        col("scope", nullable=False),
        col("slot", Integer, nullable=False),
        col("owner_kind", nullable=False, default="task", server_default="task"),
        ref("attempt_id", "attempts.id"),
        ref("directory_attempt_id", "directory_attempts.id"),
        col("generation", Integer, nullable=False),
        col("expires_at", Float, nullable=False),
        col("released_at", Float),
        CheckConstraint("slot >= 0 AND generation > 0"),
        CheckConstraint("owner_kind IN ('task','directory_operation')"),
        CheckConstraint(
            "(owner_kind = 'task' AND attempt_id IS NOT NULL AND directory_attempt_id IS NULL) "
            "OR (owner_kind = 'directory_operation' AND directory_attempt_id IS NOT NULL AND attempt_id IS NULL)"
        ),
    )
    Index(
        "one_occupied_slot",
        v7_leases.c.scope,
        v7_leases.c.slot,
        unique=True,
        sqlite_where=v7_leases.c.released_at.is_(None),
    )
    Index(
        "leases_active_attempt",
        v7_leases.c.attempt_id,
        sqlite_where=v7_leases.c.released_at.is_(None) & v7_leases.c.attempt_id.is_not(None),
    )
    Index(
        "leases_active_dir_attempt",
        v7_leases.c.directory_attempt_id,
        sqlite_where=v7_leases.c.released_at.is_(None)
        & v7_leases.c.directory_attempt_id.is_not(None),
    )
    tbl(
        "events",
        col("aggregate_id", nullable=False),
        col("sequence", Integer, nullable=False),
        ref("task_id", "tasks.id"),
        ref("attempt_id", "attempts.id"),
        ref("directory_operation_id", "directory_operations.id"),
        ref("directory_attempt_id", "directory_attempts.id"),
        col("type", nullable=False),
        col("payload", JSON, nullable=False),
        col("created_at", Float, nullable=False),
        UniqueConstraint("aggregate_id", "sequence"),
        CheckConstraint("sequence > 0"),
    )
    tbl(
        "receipts",
        ref("task_id", "tasks.id", nullable=False, unique=True),
        ref("attempt_id", "attempts.id", nullable=False),
        col("source", nullable=False),
        col("fake", Boolean, nullable=False),
        col("evidence", JSON, nullable=False),
        col("review_status", JSON),
        col("last_query_at", Float),
        col("query_started_at", Float),
        col("query_generation", Integer, nullable=False, server_default="0"),
        col("query_error"),
    )
    tbl(
        "collection_jobs",
        ref("task_id", "tasks.id", nullable=False, unique=True),
        ref("account_id", "accounts.id", nullable=False),
        col("name", nullable=False),
        col("state", nullable=False),
        col("aid", Integer),
        col("bvid"),
        col("season_id", Integer),
        col("match_count", Integer),
        col("add_sent", Boolean, nullable=False, server_default="0"),
        col("error"),
        col("owner"),
        col("due", Float, nullable=False),
    )
    tbl(
        "collection_creations",
        ref("account_id", "accounts.id", nullable=False),
        col("name", nullable=False),
        col("season_id", Integer),
        UniqueConstraint("account_id", "name"),
    )
    tbl(
        "resolutions",
        ref("task_id", "tasks.id"),
        ref("attempt_id", "attempts.id"),
        ref("directory_operation_id", "directory_operations.id"),
        ref("directory_attempt_id", "directory_attempts.id"),
        col("conclusion", nullable=False),
        col("reason", nullable=False),
        col("evidence_refs", JSON, nullable=False),
        col("source", nullable=False),
        col("created_at", Float, nullable=False),
        CheckConstraint(
            "(task_id IS NOT NULL AND attempt_id IS NOT NULL AND directory_operation_id IS NULL AND directory_attempt_id IS NULL) "
            "OR (directory_operation_id IS NOT NULL AND directory_attempt_id IS NOT NULL AND task_id IS NULL AND attempt_id IS NULL)"
        ),
    )
    tbl(
        "idempotency_keys",
        col("scope", nullable=False),
        col("key", nullable=False),
        col("request", nullable=False),
        col("http_status", Integer, nullable=False),
        col("response", JSON, nullable=False),
        UniqueConstraint("scope", "key"),
    )
    tbl(
        "schedules",
        col("version", Integer, nullable=False),
        col("enabled", Boolean, nullable=False),
        col("config", JSON, nullable=False),
        col("next_fire_at", Float),
        col("created_at", Float, nullable=False),
        CheckConstraint("version > 0"),
    )
    tbl(
        "schedule_versions",
        ref("schedule_id", "schedules.id", nullable=False),
        col("version", Integer, nullable=False),
        col("config", JSON, nullable=False),
        UniqueConstraint("schedule_id", "version"),
    )
    v7_runs = tbl(
        "schedule_runs",
        ref("schedule_id", "schedules.id", nullable=False),
        col("version", Integer, nullable=False),
        col("planned_at", Float, nullable=False),
        col("started_at", Float, nullable=False),
        col("first_missed_at", Float, nullable=False),
        col("merged_count", Integer, nullable=False),
        col("config", JSON, nullable=False),
        col("status", nullable=False),
        col("candidates", JSON),
        col("owner"),
        col("generation", Integer, nullable=False),
        col("expires_at", Float),
        col("error"),
        UniqueConstraint("schedule_id", "version", "planned_at"),
        CheckConstraint(
            "status IN ('PENDING','DISPATCHING','COMPLETED','COMPLETED_WITH_ERRORS','SKIPPED')"
        ),
    )
    Index("schedule_runs_schedule_planned", v7_runs.c.schedule_id, v7_runs.c.planned_at)
    Index(
        "schedule_runs_active",
        v7_runs.c.status,
        v7_runs.c.expires_at,
        sqlite_where=v7_runs.c.status.in_(["PENDING", "DISPATCHING"]),
    )
    tbl(
        "schedule_run_works",
        ref("run_id", "schedule_runs.id", nullable=False),
        col("directory", nullable=False),
        ref("work_id", "upload_works.id"),
        col("status", nullable=False),
        col("error", JSON),
        UniqueConstraint("run_id", "directory"),
    )
    tbl(
        "schedule_run_tasks",
        ref("run_id", "schedule_runs.id", nullable=False),
        ref("run_work_id", "schedule_run_works.id", nullable=False),
        ref("task_id", "tasks.id", nullable=False),
        col("created", Boolean, nullable=False),
        UniqueConstraint("run_work_id", "task_id"),
    )
    tbl(
        "schedule_run_directory_operations",
        ref("run_id", "schedule_runs.id", nullable=False),
        ref("run_work_id", "schedule_run_works.id", nullable=False),
        ref("directory_operation_id", "directory_operations.id", nullable=False),
        col("created", Boolean, nullable=False),
        UniqueConstraint("run_work_id", "directory_operation_id"),
    )
    return m


def _ddl_map_for(meta: MetaData) -> dict[str, str]:
    mem_engine = create_engine("sqlite:///:memory:")
    try:
        return db.expected_ddl_map(mem_engine, meta)
    finally:
        mem_engine.dispose()


@lru_cache(maxsize=1)
def _v5_expected_ddl() -> dict[str, str]:
    return _ddl_map_for(_build_v5_metadata())


@lru_cache(maxsize=1)
def _v6_expected_ddl() -> dict[str, str]:
    return _ddl_map_for(_build_v6_metadata())


@lru_cache(maxsize=1)
def _v7_expected_ddl() -> dict[str, str]:
    return _ddl_map_for(_build_v7_metadata())


@lru_cache(maxsize=1)
def _v8_expected_ddl() -> dict[str, str]:
    return _ddl_map_for(db.metadata)


@contextmanager
def _migration_lock(data_dir: Path):
    """升级与回退 OS 内核托管独占文件锁（进程强杀/断电后由内核自动释放，不会永久残留锁死）。"""
    data_dir.mkdir(parents=True, exist_ok=True)
    lock_path = data_dir / MIGRATION_LOCK_FILENAME
    stream = lock_path.open("a+b")
    try:
        stream.seek(0)
        if os.name == "nt":
            import msvcrt

            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise Problem(
                    "migration_busy",
                    f"已有升级或回退操作正在进行，请稍后重试\n{lock_path}",
                    409,
                ) from exc
        else:
            import fcntl

            try:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise Problem(
                    "migration_busy",
                    f"已有升级或回退操作正在进行，请稍后重试\n{lock_path}",
                    409,
                ) from exc
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
    finally:
        stream.close()


def _check_no_active_executions(database_path: Path, *, lease_window_seconds: float = 30.0) -> None:
    """升级前核查原库不存在活跃运行中的 Worker、租约、账号维护、远端查询、定时派发或合集归集。"""
    current_time = now()
    cutoff = current_time - lease_window_seconds
    with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)) as conn:
        active_worker = conn.execute(
            "SELECT id, pid FROM workers WHERE status = 'RUNNING' AND heartbeat_at > ? LIMIT 1",
            (cutoff,),
        ).fetchone()
        if active_worker:
            raise Problem(
                "migration_active_worker",
                f"检测到仍在运行的旧 Worker（pid={active_worker[1]}），请先完全停止后再升级",
                409,
            )
        active_lease = conn.execute(
            "SELECT id, scope FROM leases WHERE released_at IS NULL AND expires_at > ? LIMIT 1",
            (current_time,),
        ).fetchone()
        if active_lease:
            raise Problem(
                "migration_active_worker",
                f"检测到尚未释放的活跃执行租约（{active_lease[1]}），请先停止所有旧执行后再升级",
                409,
            )
        active_maint = conn.execute(
            "SELECT id, kind FROM account_maintenance WHERE status IN ('STARTING','RUNNING','VERIFYING') LIMIT 1"
        ).fetchone()
        if active_maint:
            raise Problem(
                "migration_active_worker",
                f"检测到仍在进行的账号维护操作（{active_maint[1]}），请先等待退出后再升级",
                409,
            )
        active_query = conn.execute(
            "SELECT id FROM remote_queries WHERE status IN ('STARTING','RUNNING') LIMIT 1"
        ).fetchone()
        if active_query:
            raise Problem(
                "migration_active_worker",
                "检测到仍在进行的远端状态查询，请先等待退出后再升级",
                409,
            )
        active_schedule = conn.execute(
            "SELECT id FROM schedule_runs WHERE status = 'DISPATCHING' AND (expires_at IS NULL OR expires_at > ?) LIMIT 1",
            (current_time,),
        ).fetchone()
        if active_schedule:
            raise Problem(
                "migration_active_worker",
                "检测到仍在派发中的定时任务轮次，请先停止旧调度并等待退出后再升级",
                409,
            )
        active_collection = conn.execute(
            "SELECT id FROM collection_jobs WHERE owner IS NOT NULL LIMIT 1"
        ).fetchone()
        if active_collection:
            raise Problem(
                "migration_active_worker",
                "检测到仍有归集任务被旧执行者占用，请先停止旧后台后再升级",
                409,
            )


def _database_content_fingerprint(database_path: Path) -> str:
    """对升级后数据库全部业务表的完整行内容计算确定性摘要，用于拦截任何新增/修改后的静默回退。"""
    hasher = blake2b(digest_size=32)
    with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)) as conn:
        tables = sorted(
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        )
        for table_name in tables:
            hasher.update(table_name.encode("utf-8") + b"\x00")
            cols = [row[1] for row in conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()]
            order_clause = ", ".join(f'"{c}"' for c in cols)
            for row in conn.execute(
                f'SELECT {order_clause} FROM "{table_name}" ORDER BY {order_clause}'
            ):
                hasher.update(canonical(list(row)).encode("utf-8") + b"\n")
    return hasher.hexdigest()


def read_migration_state(data_dir: Path) -> dict | None:
    """只读读取升级状态文件；不存在返回 None，文件损坏或格式无效抛出 migration_incomplete。"""
    state_path = Path(data_dir) / MIGRATION_STATE_FILENAME
    if not state_path.exists():
        return None
    try:
        value = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Problem("migration_incomplete", "升级状态文件损坏，请先人工核查", 503) from exc
    if not isinstance(value, dict):
        raise Problem("migration_incomplete", "升级状态文件格式无效，请先人工核查", 503)
    return value


def _safe_is_dir(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False


def _safe_is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError:
        return False


def is_relocated_portable_state_root(configured_root: Path, default_sibling: Path) -> bool:
    """判断便携版配置中的 state_root 是否指向整目录复制前的旧便携默认私有目录。

    仅当满足以下全部条件时返回 True（其余场景保留为显式外部 state_root）：
    1. 配置路径与当前目标工作区的默认同级私有目录互不包含且不是同一路径；
    2. 末级目录名与默认同级私有目录名一致（bilibili-private / baidu-private）；
    3. 当前目标工作区已存在本地默认同级私有目录，或原配置父目录本身是另一个便携工作区
       （含 core/、engine.json 或 baidu-engine.json）。
    """
    try:
        norm_configured = Path(lexical_root(str(configured_root)))
        norm_default = Path(lexical_root(str(default_sibling)))
    except Problem:
        return False
    if norm_configured.is_relative_to(norm_default) or norm_default.is_relative_to(norm_configured):
        return False
    if norm_configured.name.lower() != norm_default.name.lower():
        return False
    if _safe_is_dir(default_sibling):
        return True
    old_parent = norm_configured.parent
    if old_parent == norm_configured:
        return False
    return (
        _safe_is_dir(old_parent / "core")
        or _safe_is_file(old_parent / "engine.json")
        or _safe_is_file(old_parent / "baidu-engine.json")
        or _safe_is_file(old_parent / "gdrive-engine.json")
    )


def _is_regular_file_under(root: Path, candidate: Path) -> bool:
    """校验候选文件为普通文件且从 root 到文件本身不存在符号链接或重解析点。"""
    if not candidate.is_file():
        return False
    current = candidate
    while True:
        if is_reparse_point(current):
            return False
        if current == root:
            break
        parent = current.parent
        if parent == current:
            return False
        current = parent
    return True


def _resolve_credential_file(root: Path, cred_ref: str) -> tuple[Path | None, Path]:
    """按 B 站与百度两引擎真实存储规则解析凭据文件路径。

    真实引擎均将相对文件名存放在 <state_root>/credentials/<credential_reference>；
    同时兼容绝对路径、已带 credentials/ 前缀的相对路径及旧测试直放根目录格式，
    拒绝路径穿越（..）、盘符相对路径、NTFS ADS（:）与符号链接。
    """
    if "\x00" in cred_ref:
        return None, root / "credentials"
    ref_path = Path(cred_ref)
    if ref_path.is_absolute():
        if ref_path.is_file() and not is_reparse_point(ref_path):
            return ref_path, ref_path
        return None, ref_path
    if (
        ":" in cred_ref
        or ".." in ref_path.parts
        or any(part in ("", ".") for part in ref_path.parts)
    ):
        return None, root / "credentials" / cred_ref
    if len(ref_path.parts) == 1:
        canonical_path = root / "credentials" / ref_path
        if _is_regular_file_under(root, canonical_path):
            return canonical_path, canonical_path
        legacy_path = root / ref_path
        if _is_regular_file_under(root, legacy_path):
            return legacy_path, canonical_path
        return None, canonical_path
    direct_path = root / ref_path
    if _is_regular_file_under(root, direct_path):
        return direct_path, direct_path
    return None, direct_path


def _snapshot_companions(config, backup_dir: Path) -> list[dict]:
    """备份同部署配套引擎配置、Core 请求与证据子目录及各平台私有目录（支持失败时完整还原）。"""
    companions = []
    companion_root = backup_dir / "companions"
    resolved_backup = backup_dir.resolve()
    seen_files: set[Path] = set()
    seen_dirs: set[Path] = set()
    discovered_state_roots: list[tuple[str, Path, bool]] = []
    is_portable_layout = config.data_dir.name.lower() == "core"
    sibling_bili = config.data_dir.parent / "bilibili-private"
    sibling_baidu = config.data_dir.parent / "baidu-private"
    sibling_gdrive = config.data_dir.parent / "gdrive-private"
    with closing(sqlite3.connect(config.database.as_uri() + "?mode=ro", uri=True)) as conn:
        platforms_with_accounts = {
            row[0]
            for row in conn.execute(
                "SELECT DISTINCT platform FROM accounts WHERE platform IN ('bilibili','baidu','gdrive')"
            ).fetchall()
        }

    def _validate_private_dir(candidate: Path, *, required: bool) -> Path | None:
        if not candidate.exists():
            if required:
                raise Problem(
                    "migration_failed",
                    f"引擎配置引用的私有目录不存在，请先核查\n{candidate}",
                    503,
                )
            return None
        if is_reparse_point(candidate):
            raise Problem(
                "migration_failed",
                f"配套私有目录不能为符号链接或目录联接\n{candidate}",
                503,
            )
        if not candidate.is_dir():
            if required:
                raise Problem(
                    "migration_failed",
                    f"引擎配置引用的私有路径不是目录\n{candidate}",
                    503,
                )
            return None
        resolved = candidate.resolve()
        if resolved.parent == resolved:
            raise Problem(
                "migration_failed",
                f"配套私有目录不能指向盘符根目录\n{candidate}",
                503,
            )
        if resolved.is_relative_to(resolved_backup) or resolved_backup.is_relative_to(resolved):
            return None
        for existing in seen_dirs:
            if resolved == existing:
                return None
            if resolved.is_relative_to(existing) or existing.is_relative_to(resolved):
                raise Problem(
                    "migration_failed",
                    f"配套私有目录存在嵌套包含关系，请先核查配置\n{candidate}\n{existing}",
                    503,
                )
        return resolved

    config_files = [
        ("engine", config.data_dir / "engine.json"),
        ("engine", config.data_dir.parent / "engine.json"),
        ("baidu-engine", config.data_dir / "baidu-engine.json"),
        ("baidu-engine", config.data_dir.parent / "baidu-engine.json"),
        ("gdrive-engine", config.data_dir / "gdrive-engine.json"),
        ("gdrive-engine", config.data_dir.parent / "gdrive-engine.json"),
    ]
    for idx, (prefix, engine_file) in enumerate(config_files):
        if engine_file.exists():
            if is_reparse_point(engine_file) or not engine_file.is_file():
                raise Problem(
                    "migration_failed",
                    f"配套引擎配置文件无效或为链接\n{engine_file}",
                    503,
                )
            resolved = engine_file.resolve()
            if resolved in seen_files:
                continue
            seen_files.add(resolved)
            dst = companion_root / f"{prefix}-{idx}.json"
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(engine_file, dst)
            companions.append({"kind": "file", "source": str(engine_file), "backup": str(dst)})
            # 严格解析并复验配置文件声明的外部私有根，损坏或指向无效路径时立即阻断
            try:
                parsed = json.loads(engine_file.read_text(encoding="utf-8"))
                if not isinstance(parsed, dict):
                    raise ValueError("Expected JSON object")
            except (OSError, ValueError) as exc:
                raise Problem(
                    "migration_failed",
                    f"现有引擎配置文件损坏，请先核查\n{engine_file}",
                    503,
                ) from exc
            if "state_root" in parsed and parsed["state_root"] is not None:
                raw_state_root = parsed["state_root"]
                if not isinstance(raw_state_root, str) or not raw_state_root.strip():
                    raise Problem(
                        "migration_failed",
                        f"引擎配置文件中的 state_root 无效\n{engine_file}",
                        503,
                    )
                try:
                    normalized_root = Path(lexical_root(raw_state_root))
                except Problem as exc:
                    raise Problem(
                        "migration_failed",
                        f"引擎配置文件中的外部私有目录不受支持（拒绝 UNC/相对路径/重解析点）\n{raw_state_root}",
                        503,
                    ) from exc
                platform_for_prefix = {
                    "engine": "bilibili",
                    "baidu-engine": "baidu",
                    "gdrive-engine": "gdrive",
                }[prefix]
                default_sibling = {
                    "engine": sibling_bili,
                    "baidu-engine": sibling_baidu,
                    "gdrive-engine": sibling_gdrive,
                }[prefix]
                effective_root = normalized_root
                if is_portable_layout and is_relocated_portable_state_root(
                    normalized_root, default_sibling
                ):
                    effective_root = default_sibling
                is_unused_default_sibling = (
                    is_portable_layout
                    and os.path.normcase(str(Path(lexical_root(str(effective_root)))))
                    == os.path.normcase(str(Path(lexical_root(str(default_sibling)))))
                    and platform_for_prefix not in platforms_with_accounts
                )
                discovered_state_roots.append(
                    (f"{prefix}-ext", effective_root, not is_unused_default_sibling)
                )
        elif is_portable_layout and engine_file.parent == config.data_dir.parent:
            # 便携布局下记录升级前原本不存在的同级引擎配置，回退时清理本次升级新建的配置
            companions.append({"kind": "absent_file", "source": str(engine_file), "backup": None})

    if is_portable_layout:
        runtime_cfg_file = config.data_dir.parent / "runtime-config.json"
        if runtime_cfg_file.exists():
            if is_reparse_point(runtime_cfg_file) or not runtime_cfg_file.is_file():
                raise Problem(
                    "migration_failed",
                    f"配套运行配置文件无效或为链接\n{runtime_cfg_file}",
                    503,
                )
            resolved_rt = runtime_cfg_file.resolve()
            if resolved_rt not in seen_files:
                seen_files.add(resolved_rt)
                dst_rt = companion_root / "runtime-config.json"
                dst_rt.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(runtime_cfg_file, dst_rt)
                companions.append(
                    {"kind": "file", "source": str(runtime_cfg_file), "backup": str(dst_rt)}
                )
        else:
            companions.append(
                {"kind": "absent_file", "source": str(runtime_cfg_file), "backup": None}
            )

    dir_candidates: list[tuple[str, Path, bool]] = [
        ("core-requests", config.request_logs, False),
        ("core-executions", config.data_dir / "executions", False),
        ("core-maintenance", config.data_dir / "maintenance", False),
        ("core-queries", config.data_dir / "queries", False),
        ("core-collections", config.data_dir / "collections", False),
    ]
    if config.bilibili is not None:
        dir_candidates.append(("bilibili-private", config.bilibili.state_root, False))
    if config.baidu is not None:
        dir_candidates.append(("baidu-private", config.baidu.state_root, False))
    if getattr(config, "gdrive", None) is not None:
        dir_candidates.append(("gdrive-private", config.gdrive.state_root, False))
    dir_candidates.append(("bilibili-private", sibling_bili, False))
    dir_candidates.append(("baidu-private", sibling_baidu, False))
    dir_candidates.append(("gdrive-private", sibling_gdrive, False))
    if is_portable_layout:
        for absent_dir in (sibling_bili, sibling_baidu, sibling_gdrive):
            if not absent_dir.exists():
                companions.append({"kind": "absent_dir", "source": str(absent_dir), "backup": None})
    for label, ext_root, required in discovered_state_roots:
        dir_candidates.append((label, ext_root, required))

    for idx, (label, private_dir, required) in enumerate(dir_candidates):
        resolved = _validate_private_dir(private_dir, required=required)
        if resolved is not None:
            seen_dirs.add(resolved)
            dst = companion_root / f"{label}-{idx}"
            shutil.copytree(private_dir, dst)
            companions.append({"kind": "dir", "source": str(private_dir), "backup": str(dst)})
    return companions


def _verify_companion_backups(companions) -> list[dict]:
    """回退写库前预检所有配套备份条目完整性，缺失或损坏直接阻止回退。"""
    if not isinstance(companions, list):
        raise Problem("rollback_unavailable", "升级状态中的配套备份清单无效，已阻止回退", 409)
    for item in companions:
        if not isinstance(item, dict):
            raise Problem("rollback_unavailable", "升级状态中的配套备份项无效，已阻止回退", 409)
        kind = item.get("kind")
        source = item.get("source")
        backup = item.get("backup")
        if (
            kind not in ("file", "dir", "absent_file", "absent_dir")
            or not isinstance(source, str)
            or not source
        ):
            raise Problem("rollback_unavailable", "升级状态中的配套备份条目损坏，已阻止回退", 409)
        if kind == "file":
            if not isinstance(backup, str) or not Path(backup).is_file():
                raise Problem(
                    "rollback_unavailable",
                    f"升级前配套配置文件备份缺失，已阻止回退以保护当前数据\n{source}",
                    409,
                )
        elif kind == "dir":
            if not isinstance(backup, str) or not Path(backup).is_dir():
                raise Problem(
                    "rollback_unavailable",
                    f"升级前配套私有目录备份缺失，已阻止回退以保护当前数据\n{source}",
                    409,
                )
    return companions


def _restore_companions(companions: list[dict]) -> None:
    """在回退时按清单原子恢复升级前的配套配置文件与私有目录，绝不静默跳过缺失备份或误删原目录。"""
    for item in companions:
        kind = item["kind"]
        src = Path(item["source"])
        if kind == "absent_file":
            if src.is_file() or src.is_symlink():
                src.unlink(missing_ok=True)
            continue
        if kind == "absent_dir":
            if (
                src.exists()
                and not is_reparse_point(src)
                and src.is_dir()
                and not any(src.iterdir())
            ):
                src.rmdir()
            continue
        bkp = Path(item["backup"])
        if kind == "file":
            if not bkp.is_file():
                raise Problem("rollback_unavailable", f"配套文件备份缺失\n{bkp}", 409)
            src.parent.mkdir(parents=True, exist_ok=True)
            tmp = src.with_name(f".{src.name}.{uid()}.restore.tmp")
            try:
                shutil.copy2(bkp, tmp)
                os.replace(tmp, src)
            finally:
                tmp.unlink(missing_ok=True)
        elif kind == "dir":
            if not bkp.is_dir():
                raise Problem("rollback_unavailable", f"配套目录备份缺失\n{bkp}", 409)
            src.parent.mkdir(parents=True, exist_ok=True)
            staging = src.with_name(f".{src.name}.{uid()}.restore.tmp")
            old_dir = src.with_name(f".{src.name}.{uid()}.old.tmp")
            replaced = False
            try:
                shutil.copytree(bkp, staging)
                if src.exists():
                    src.rename(old_dir)
                staging.rename(src)
                replaced = True
            except BaseException:
                if old_dir.exists() and not src.exists():
                    try:
                        old_dir.rename(src)
                    except OSError:
                        pass
                raise
            finally:
                if staging.exists():
                    shutil.rmtree(staging, ignore_errors=True)
                if replaced and old_dir.exists():
                    shutil.rmtree(old_dir, ignore_errors=True)
        else:
            raise Problem("rollback_unavailable", f"未知的配套备份类型：{kind}", 409)


def _valid_deployment_id(value) -> bool:
    try:
        parsed = UUID(value)
        return parsed.version == 4 and str(parsed) == value
    except (ValueError, TypeError, AttributeError):
        return False


def _has_nonempty_wal(database_path: Path) -> bool:
    wal = Path(str(database_path) + "-wal")
    try:
        return wal.is_file() and wal.stat().st_size > 0
    except OSError:
        return False


def inspect_database(database_path: Path) -> dict:
    """严格只读识别数据库：区分空库、v5/v6/v7 可升级、v8 现行、未收尾 WAL 与不受支持库，绝不写盘或产生 WAL。"""
    path = Path(database_path)
    if not path.exists() or path.stat().st_size == 0:
        return {"status": "empty", "version": None, "deployment_id": None}
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
            rows = conn.execute(
                "SELECT name, sql FROM sqlite_master WHERE type IN ('table','index') AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
            if not rows:
                return {"status": "empty", "version": None, "deployment_id": None}
            actual = {name: db.normalize_sql(sql) for name, sql in rows if sql}
            for expected_ddl, expected_version, status_name in (
                (_v8_expected_ddl(), db.SCHEMA_VERSION, "v8_current"),
                (_v7_expected_ddl(), V7_SCHEMA_VERSION, "v7_upgradeable"),
                (_v6_expected_ddl(), V6_SCHEMA_VERSION, "v6_upgradeable"),
                (_v5_expected_ddl(), V5_SCHEMA_VERSION, "v5_upgradeable"),
            ):
                if actual == expected_ddl:
                    ver_rows = conn.execute(
                        "SELECT id, version, deployment_id FROM schema_version"
                    ).fetchall()
                    if (
                        len(ver_rows) == 1
                        and ver_rows[0][0] == "core"
                        and ver_rows[0][1] == expected_version
                        and _valid_deployment_id(ver_rows[0][2])
                    ):
                        return {
                            "status": status_name,
                            "version": expected_version,
                            "deployment_id": ver_rows[0][2],
                        }
    except sqlite3.DatabaseError:
        if _has_nonempty_wal(path):
            return {"status": "wal_recovery_required", "version": None, "deployment_id": None}
    return {"status": "unsupported", "version": None, "deployment_id": None}


def _consistent_sqlite_backup(source: Path, dest: Path) -> None:
    """使用 SQLite 在线备份 API 生成一致快照（兼容 WAL），并核验完整性与外键。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    with (
        closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src,
        closing(sqlite3.connect(dest)) as dst,
    ):
        src.backup(dst)
    with closing(sqlite3.connect(dest)) as verify:
        verify.execute("PRAGMA foreign_keys=ON")
        integrity = verify.execute("PRAGMA integrity_check").fetchone()
        if not integrity or integrity[0] != "ok":
            raise Problem("backup_failed", "升级前一致备份完整性校验失败", 503)
        if verify.execute("PRAGMA foreign_key_check").fetchall():
            raise Problem("backup_failed", "升级前一致备份外键一致性校验失败", 503)


def _business_row_counts(database_path: Path, tables=TRACKED_BUSINESS_TABLES) -> dict[str, int]:
    with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)) as conn:
        return {
            table_name: conn.execute(f"SELECT count(*) FROM {table_name}").fetchone()[0]
            for table_name in tables
        }


def _compile_current_ddl() -> tuple[dict[str, str], dict[str, str]]:
    mem_engine = create_engine("sqlite:///:memory:")
    try:
        tables = {
            t.name: str(CreateTable(t).compile(mem_engine)) for t in db.metadata.tables.values()
        }
        indexes = {}
        for relation in db.metadata.tables.values():
            for idx in relation.indexes:
                indexes[idx.name] = str(CreateIndex(idx).compile(mem_engine))
        return tables, indexes
    finally:
        mem_engine.dispose()


def _verify_sqlite_integrity(database_path: Path, *, readonly: bool = False) -> None:
    """独立连接显式开启外键复核外键与完整性，确保提交后或恢复后 100% 干净。"""
    conn = (
        sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True)
        if readonly
        else sqlite3.connect(database_path)
    )
    with closing(conn) as verify:
        verify.execute("PRAGMA foreign_keys=ON")
        if verify.execute("PRAGMA foreign_key_check").fetchall():
            raise Problem("migration_failed", "升级后数据库外键复核失败", 503)
        integrity = verify.execute("PRAGMA integrity_check").fetchone()
        if not integrity or integrity[0] != "ok":
            raise Problem("migration_failed", "升级后数据库完整性复核失败", 503)


def _assert_business_row_counts(pre_counts: dict[str, int], post_counts: dict[str, int]) -> None:
    for table_name, expected_count in pre_counts.items():
        if post_counts.get(table_name) != expected_count:
            raise Problem(
                "migration_failed",
                f"升级后 {table_name} 业务行数与原库不符，请核对备份",
                503,
            )


def _rebuild_v8_platform_constraint_tables_in_tx(
    conn: sqlite3.Connection, table_ddl: dict[str, str], prefix: str
) -> None:
    """在已开启 legacy_alter_table=ON 的事务内重建 accounts / account_maintenance / engine_operations 以扩展 gdrive 平台约束。"""
    conn.execute("DROP INDEX IF EXISTS one_active_account_maintenance")
    conn.execute("DROP INDEX IF EXISTS one_engine_op_per_task_round")
    conn.execute("DROP INDEX IF EXISTS one_engine_op_per_dir_round")

    for name in ("accounts", "account_maintenance", "engine_operations"):
        conn.execute(f'ALTER TABLE "{name}" RENAME TO "{prefix}_{name}"')
        conn.execute(table_ddl[name])

    conn.execute(
        f"""
        INSERT INTO accounts (
            id, platform, reference, display_name, concurrency_limit,
            remote_user_id, credential_reference, enabled, version, preferences
        )
        SELECT
            id, platform, reference, display_name, concurrency_limit,
            remote_user_id, credential_reference, enabled, version, preferences
        FROM {prefix}_accounts
        """
    )
    conn.execute(
        f"""
        INSERT INTO account_maintenance (
            id, account_id, platform, kind, status, generation, expected_mid,
            old_credential_reference, credential_reference, execution, result,
            error, created_at, updated_at
        )
        SELECT
            id, account_id, platform, kind, status, generation, expected_mid,
            old_credential_reference, credential_reference, execution, result,
            error, created_at, updated_at
        FROM {prefix}_account_maintenance
        """
    )
    conn.execute(
        f"""
        INSERT INTO engine_operations (
            id, platform, owner_kind, task_id, directory_operation_id,
            submission_round, account_id, remote_user_id, input_digest,
            frozen_input, engine_build_id, checkpoint_ref, accepted_at,
            finalize_intent, created_at, updated_at
        )
        SELECT
            id, platform, owner_kind, task_id, directory_operation_id,
            submission_round, account_id, remote_user_id, input_digest,
            frozen_input, engine_build_id, checkpoint_ref, accepted_at,
            finalize_intent, created_at, updated_at
        FROM {prefix}_engine_operations
        """
    )
    for name in ("accounts", "account_maintenance", "engine_operations"):
        conn.execute(f'DROP TABLE "{prefix}_{name}"')


def _execute_v7_to_v8_sql(database_path: Path) -> None:
    """在单一 SQLite 事务内完成 v7 → v8 迁移：扩展 3 张表的平台检查约束纳入 gdrive 并完整恢复索引。"""
    table_ddl, index_ddl = _compile_current_ddl()
    with closing(sqlite3.connect(database_path, isolation_level=None)) as conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("PRAGMA legacy_alter_table=ON")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("BEGIN IMMEDIATE")
        try:
            _rebuild_v8_platform_constraint_tables_in_tx(conn, table_ddl, "__v7")
            conn.execute("PRAGMA legacy_alter_table=OFF")

            for idx_name in (
                "one_active_account_maintenance",
                "one_engine_op_per_task_round",
                "one_engine_op_per_dir_round",
            ):
                conn.execute(index_ddl[idx_name])

            conn.execute(
                "UPDATE schema_version SET version = ? WHERE id = 'core'",
                (db.SCHEMA_VERSION,),
            )

            fk_errors = conn.execute("PRAGMA foreign_key_check").fetchall()
            if fk_errors:
                raise Problem("migration_failed", f"升级后外键校验失败: {fk_errors[:3]}", 503)
            integrity = conn.execute("PRAGMA integrity_check").fetchone()
            if not integrity or integrity[0] != "ok":
                raise Problem("migration_failed", "升级后数据库完整性校验失败", 503)

            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    _verify_sqlite_integrity(database_path)


def _execute_v6_to_v8_sql(database_path: Path) -> None:
    """在单一 SQLite 事务内完成 v6 → v8 一步迁移：删 5 张无读表、leases 改整数主键、扩展 gdrive 约束并补齐全部热点索引。"""
    table_ddl, index_ddl = _compile_current_ddl()
    dropped_tables = (
        "task_assets",
        "upload_unit_assets",
        "assets",
        "outbox_events",
        "upload_drafts",
    )

    with closing(sqlite3.connect(database_path, isolation_level=None)) as conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("PRAGMA legacy_alter_table=ON")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("BEGIN IMMEDIATE")
        try:
            for name in dropped_tables:
                conn.execute(f'DROP TABLE "{name}"')

            _rebuild_v8_platform_constraint_tables_in_tx(conn, table_ddl, "__v6")

            conn.execute("DROP INDEX IF EXISTS one_occupied_slot")
            conn.execute('ALTER TABLE "leases" RENAME TO "__v6_leases"')
            conn.execute(table_ddl["leases"])
            # 按原插入顺序重排 leases 紧凑整数主键，保留全部历史与活跃租约记录
            conn.execute(
                """
                INSERT INTO leases (
                    scope, slot, owner_kind, attempt_id, directory_attempt_id,
                    generation, expires_at, released_at
                )
                SELECT
                    scope, slot, owner_kind, attempt_id, directory_attempt_id,
                    generation, expires_at, released_at
                FROM __v6_leases
                ORDER BY rowid
                """
            )
            conn.execute('DROP TABLE "__v6_leases"')
            conn.execute("PRAGMA legacy_alter_table=OFF")

            for idx_name in (
                "one_active_account_maintenance",
                "one_engine_op_per_task_round",
                "one_engine_op_per_dir_round",
                "one_occupied_slot",
                *_V7_NEW_INDEXES,
            ):
                conn.execute(index_ddl[idx_name])

            conn.execute(
                "UPDATE schema_version SET version = ? WHERE id = 'core'",
                (db.SCHEMA_VERSION,),
            )

            fk_errors = conn.execute("PRAGMA foreign_key_check").fetchall()
            if fk_errors:
                raise Problem("migration_failed", f"升级后外键校验失败: {fk_errors[:3]}", 503)
            integrity = conn.execute("PRAGMA integrity_check").fetchone()
            if not integrity or integrity[0] != "ok":
                raise Problem("migration_failed", "升级后数据库完整性校验失败", 503)

            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    _verify_sqlite_integrity(database_path)


def _execute_v5_to_v8_sql(database_path: Path) -> None:
    """在单一 SQLite 事务内完成 0.2.0 v5 → v8 一步迁移，绝不留存半成品中间版本。"""
    table_ddl, index_ddl = _compile_current_ddl()
    rebuilt_tables = [
        "accounts",
        "account_maintenance",
        "upload_units",
        "tasks",
        "remote_queries",
        "leases",
        "events",
        "resolutions",
    ]
    new_tables = [
        "directory_ledgers",
        "directory_operations",
        "submission_batches",
        "batch_members",
        "directory_attempts",
        "engine_operations",
        "schedule_run_directory_operations",
    ]
    dropped_v5_tables = (
        "task_assets",
        "upload_unit_assets",
        "assets",
        "outbox_events",
    )
    new_indexes = (
        "one_active_directory_attempt",
        "one_engine_op_per_task_round",
        "one_engine_op_per_dir_round",
        "one_task_remote_query_gen",
        "one_dir_remote_query_gen",
        *_V7_NEW_INDEXES,
    )

    with closing(sqlite3.connect(database_path, isolation_level=None)) as conn:
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute("PRAGMA legacy_alter_table=ON")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("BEGIN IMMEDIATE")
        try:
            # 1. 创建全部新增表并清理已淘汰的无读表
            for name in new_tables:
                conn.execute(table_ddl[name])
            for name in dropped_v5_tables:
                conn.execute(f'DROP TABLE "{name}"')

            # 2. 卸除重建表上的非自动索引，随后逐表重建并搬迁数据
            conn.execute("DROP INDEX IF EXISTS one_active_account_maintenance")
            conn.execute("DROP INDEX IF EXISTS one_occupied_slot")

            for name in rebuilt_tables:
                conn.execute(f'ALTER TABLE "{name}" RENAME TO "__v5_{name}"')
                conn.execute(table_ddl[name])

            # accounts：移除废弃 status 列，历史 status != 'ACTIVE' 保守折叠为 enabled = 0
            conn.execute(
                """
                INSERT INTO accounts (
                    id, platform, reference, display_name, concurrency_limit,
                    remote_user_id, credential_reference, enabled, version, preferences
                )
                SELECT
                    id, platform, reference, display_name, concurrency_limit,
                    remote_user_id, credential_reference,
                    CASE WHEN status != 'ACTIVE' THEN 0 ELSE enabled END,
                    version, '{}'
                FROM __v5_accounts
                """
            )
            # account_maintenance：历史记录均为 Bilibili 账号维护
            conn.execute(
                """
                INSERT INTO account_maintenance (
                    id, account_id, platform, kind, status, generation, expected_mid,
                    old_credential_reference, credential_reference, execution, result,
                    error, created_at, updated_at
                )
                SELECT
                    id, account_id, 'bilibili', kind, status, generation, expected_mid,
                    old_credential_reference, credential_reference, execution, result,
                    error, created_at, updated_at
                FROM __v5_account_maintenance
                """
            )
            # upload_units：放宽 mode 约束至包含 file_set
            conn.execute(
                """
                INSERT INTO upload_units (id, work_id, logical_id, mode, snapshot)
                SELECT id, work_id, logical_id, mode, snapshot FROM __v5_upload_units
                """
            )
            # tasks：新增可空 parent_directory_operation_id
            conn.execute(
                """
                INSERT INTO tasks (
                    id, work_id, unit_id, target_id, ledger_id, account_id,
                    previous_task_id, parent_directory_operation_id, submission_round,
                    status, version, snapshot, execution_type, scheduled_at,
                    max_lateness_seconds, retry_policy, attempt_count, next_attempt_at,
                    current_attempt_id, fence, cancel_requested_at, created_at,
                    updated_at, completed_at
                )
                SELECT
                    id, work_id, unit_id, target_id, ledger_id, account_id,
                    previous_task_id, NULL, submission_round,
                    status, version, snapshot, execution_type, scheduled_at,
                    max_lateness_seconds, retry_policy, attempt_count, next_attempt_at,
                    current_attempt_id, fence, cancel_requested_at, created_at,
                    updated_at, completed_at
                FROM __v5_tasks
                """
            )
            # remote_queries：历史记录均关联 task_id
            conn.execute(
                """
                INSERT INTO remote_queries (
                    id, account_id, task_id, directory_operation_id, status, generation,
                    execution, result, error, started_at, ended_at
                )
                SELECT
                    id, account_id, task_id, NULL, status, generation,
                    execution, result, error, started_at, ended_at
                FROM __v5_remote_queries
                """
            )
            # leases：历史租约均归属 task，按原插入序转为紧凑整数主键
            conn.execute(
                """
                INSERT INTO leases (
                    scope, slot, owner_kind, attempt_id, directory_attempt_id,
                    generation, expires_at, released_at
                )
                SELECT
                    scope, slot, 'task', attempt_id, NULL,
                    generation, expires_at, released_at
                FROM __v5_leases
                ORDER BY rowid
                """
            )
            # events：新增目录操作可空关联列
            conn.execute(
                """
                INSERT INTO events (
                    id, aggregate_id, sequence, task_id, attempt_id,
                    directory_operation_id, directory_attempt_id, type, payload, created_at
                )
                SELECT
                    id, aggregate_id, sequence, task_id, attempt_id,
                    NULL, NULL, type, payload, created_at
                FROM __v5_events
                """
            )
            # resolutions：新增目录操作人工处置可空列
            conn.execute(
                """
                INSERT INTO resolutions (
                    id, task_id, attempt_id, directory_operation_id, directory_attempt_id,
                    conclusion, reason, evidence_refs, source, created_at
                )
                SELECT
                    id, task_id, attempt_id, NULL, NULL,
                    conclusion, reason, evidence_refs, source, created_at
                FROM __v5_resolutions
                """
            )

            for name in rebuilt_tables:
                conn.execute(f'DROP TABLE "__v5_{name}"')
            conn.execute("PRAGMA legacy_alter_table=OFF")

            # 3. 重建与新建全部 v7 索引
            conn.execute(index_ddl["one_active_account_maintenance"])
            conn.execute(index_ddl["one_occupied_slot"])
            for idx_name in new_indexes:
                conn.execute(index_ddl[idx_name])

            # 4. 升级版本号（严格保留原 deployment_id）
            conn.execute(
                "UPDATE schema_version SET version = ? WHERE id = 'core'",
                (db.SCHEMA_VERSION,),
            )

            # 5. 提交前做完整完整性与外键核查
            fk_errors = conn.execute("PRAGMA foreign_key_check").fetchall()
            if fk_errors:
                raise Problem("migration_failed", f"升级后外键校验失败: {fk_errors[:3]}", 503)
            integrity = conn.execute("PRAGMA integrity_check").fetchone()
            if not integrity or integrity[0] != "ok":
                raise Problem("migration_failed", "升级后数据库完整性校验失败", 503)

            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    _verify_sqlite_integrity(database_path)


def upgrade_database(config, *, fault=None, companion_finalizer=None) -> dict:
    """将 v6 或 0.2.0（v5）数据库一步升级到 v7，含独占锁、一致备份、配套目录快照、崩溃续跑与全量校验。"""
    fault = fault or (lambda _stage: None)
    with _migration_lock(config.data_dir):
        return _upgrade_database_locked(
            config, fault=fault, companion_finalizer=companion_finalizer
        )


# 保持既有调用方与测试导入名兼容
upgrade_v5_to_v6 = upgrade_database


def _verify_post_upgrade_references(config) -> None:
    """升级标记完成前核查关键业务记录、凭据引用及配套引擎配置可读性。"""
    with closing(sqlite3.connect(config.database.as_uri() + "?mode=ro", uri=True)) as conn:
        fake_row = conn.execute(
            "SELECT id FROM accounts WHERE reference = 'fake-default' AND platform = 'fake'"
        ).fetchone()
        if fake_row is None:
            raise Problem("migration_failed", "升级后缺少默认 fake-default 系统账号记录", 503)
        platform_accounts = conn.execute(
            "SELECT id, platform, credential_reference FROM accounts WHERE platform IN ('bilibili','baidu','gdrive')"
        ).fetchall()

    bili_root = config.bilibili.state_root if config.bilibili is not None else None
    baidu_root = config.baidu.state_root if config.baidu is not None else None
    gdrive_root = config.gdrive.state_root if getattr(config, "gdrive", None) is not None else None
    if config.data_dir.name.lower() == "core":
        sibling_bili = config.data_dir.parent / "bilibili-private"
        sibling_baidu = config.data_dir.parent / "baidu-private"
        sibling_gdrive = config.data_dir.parent / "gdrive-private"
        bili_cfg_file = config.data_dir.parent / "engine.json"
        if bili_cfg_file.is_file():
            from upload_platform.adapters.bilibili.config import EngineConfig

            loaded_bili = EngineConfig.load(bili_cfg_file)
            bili_root = (
                sibling_bili
                if is_relocated_portable_state_root(loaded_bili.state_root, sibling_bili)
                else loaded_bili.state_root
            )
        elif bili_root is None and _safe_is_dir(sibling_bili):
            bili_root = sibling_bili
        baidu_cfg_file = config.data_dir.parent / "baidu-engine.json"
        if baidu_cfg_file.is_file():
            from upload_platform.adapters.baidu.config import BaiduEngineConfig

            loaded_baidu = BaiduEngineConfig.load(baidu_cfg_file)
            baidu_root = (
                sibling_baidu
                if is_relocated_portable_state_root(loaded_baidu.state_root, sibling_baidu)
                else loaded_baidu.state_root
            )
        elif baidu_root is None and _safe_is_dir(sibling_baidu):
            baidu_root = sibling_baidu
        gdrive_cfg_file = config.data_dir.parent / "gdrive-engine.json"
        if gdrive_cfg_file.is_file():
            from upload_platform.adapters.gdrive.config import GDriveEngineConfig

            loaded_gdrive = GDriveEngineConfig.load(gdrive_cfg_file)
            gdrive_root = (
                sibling_gdrive
                if is_relocated_portable_state_root(loaded_gdrive.state_root, sibling_gdrive)
                else loaded_gdrive.state_root
            )
        elif gdrive_root is None and _safe_is_dir(sibling_gdrive):
            gdrive_root = sibling_gdrive

    roots_by_platform = {
        "bilibili": bili_root,
        "baidu": baidu_root,
        "gdrive": gdrive_root,
    }
    for _acct_id, platform, cred_ref in platform_accounts:
        if not isinstance(cred_ref, str) or not cred_ref.strip():
            raise Problem("migration_failed", f"升级后 {platform} 账号缺少有效凭据引用", 503)
        root = roots_by_platform.get(platform)
        if root is not None:
            if not root.is_dir():
                raise Problem(
                    "migration_failed",
                    f"升级后找不到 {platform} 账号对应的私有目录，请核对配置\n{root}",
                    503,
                )
            found_path, expected_path = _resolve_credential_file(root, cred_ref)
            if found_path is None:
                raise Problem(
                    "migration_failed",
                    f"升级后找不到 {platform} 账号引用的凭据文件，请核对私有目录\n{expected_path}",
                    503,
                )


def _upgrade_database_locked(config, *, fault, companion_finalizer=None) -> dict:
    state_path = config.data_dir / MIGRATION_STATE_FILENAME
    existing_state = read_migration_state(config.data_dir)
    if existing_state is not None and existing_state.get("stage") not in (
        "backup_verified",
        "db_upgraded",
        "completed",
        "rolled_back",
    ):
        raise Problem("migration_incomplete", "升级状态文件包含未知阶段，请先人工核查", 503)

    info = inspect_database(config.database)

    # 场景 1：上次在 SQL COMMIT 后、配套配置收尾或落盘 completed 前中断，安全执行收尾
    if existing_state and existing_state.get("stage") in ("backup_verified", "db_upgraded"):
        if info["status"] == "v8_current" and info["deployment_id"] == existing_state.get(
            "deployment_id"
        ):
            backup_str = existing_state.get("backup_database")
            if not isinstance(backup_str, str) or not backup_str:
                raise Problem("migration_incomplete", "中断的升级状态缺少备份路径，请人工核查", 503)
            _verify_sqlite_integrity(config.database, readonly=True)
            post_counts = _business_row_counts(config.database)
            pre_counts = existing_state.get("pre_upgrade_counts")
            if isinstance(pre_counts, dict):
                _assert_business_row_counts(pre_counts, post_counts)
            if companion_finalizer is not None:
                companion_finalizer()
            _verify_post_upgrade_references(config)
            fault("after_companion_finalized")
            final_state = {
                **existing_state,
                "stage": "completed",
                "completed_at": now(),
                "post_upgrade_counts": post_counts,
                "post_upgrade_fingerprint": _database_content_fingerprint(config.database),
            }
            write_json(state_path, final_state)
            return {
                "status": "finalized",
                "deployment_id": info["deployment_id"],
                "backup_database": backup_str,
            }
        if existing_state.get("stage") == "db_upgraded":
            raise Problem("migration_incomplete", "中断的升级状态与当前数据库不符", 503)

    # 场景 2：已是完整 v8 且无未完成状态
    if info["status"] == "v8_current":
        if existing_state and existing_state.get("stage") not in ("completed", "rolled_back"):
            raise Problem("migration_incomplete", "存在未收尾的升级状态，请核对备份", 503)
        return {
            "status": "already_upgraded",
            "deployment_id": info["deployment_id"],
            "backup_database": existing_state.get("backup_database") if existing_state else None,
        }

    # 场景 3a：存在未收尾的非空 WAL 侧车导致只读打开受阻，明确提示先用原版本正常收尾
    if info["status"] == "wal_recovery_required":
        raise Problem(
            "migration_wal_unclean",
            "检测到未收尾的 SQLite WAL 事务日志，请先用原版本程序正常启动并退出以完成 WAL 收尾后再升级",
            409,
        )

    # 场景 3b：拒绝任何非 v5/v6/v7 精确结构的库（含 v1、v4、损坏库或陌生库），原库零修改
    if info["status"] not in ("v5_upgradeable", "v6_upgradeable", "v7_upgradeable"):
        raise Problem(
            "unsupported_database",
            "仅支持从格式 v7、v6 或 0.2.0 正式版（格式 v5）一步升级至 v8；保留原库并停止",
            503,
        )

    _check_no_active_executions(config.database, lease_window_seconds=config.lease_seconds)

    source_version = info["version"]
    deployment_id = info["deployment_id"]
    pre_tables = (
        TRACKED_BUSINESS_TABLES
        if source_version in (V6_SCHEMA_VERSION, V7_SCHEMA_VERSION)
        else V5_TRACKED_BUSINESS_TABLES
    )
    pre_counts = _business_row_counts(config.database, pre_tables)
    upgrade_id = uid()
    backup_dir = config.data_dir / "backups" / f"v{source_version}-pre-upgrade-{upgrade_id}"
    backup_db = backup_dir / "core.sqlite3"
    _consistent_sqlite_backup(config.database, backup_db)
    companion_backups = _snapshot_companions(config, backup_dir)

    state = {
        "upgrade_id": upgrade_id,
        "deployment_id": deployment_id,
        "source_version": source_version,
        "target_version": db.SCHEMA_VERSION,
        "stage": "backup_verified",
        "backup_database": str(backup_db),
        "companion_backups": companion_backups,
        "pre_upgrade_counts": pre_counts,
        "started_at": now(),
    }
    write_json(state_path, state)
    fault("after_backup_verified")

    if source_version == V7_SCHEMA_VERSION:
        _execute_v7_to_v8_sql(config.database)
    elif source_version == V6_SCHEMA_VERSION:
        _execute_v6_to_v8_sql(config.database)
    else:
        _execute_v5_to_v8_sql(config.database)
    fault("after_sql_commit")

    state["stage"] = "db_upgraded"
    state["db_upgraded_at"] = now()
    write_json(state_path, state)
    fault("after_db_upgraded")

    if companion_finalizer is not None:
        companion_finalizer()
    _verify_post_upgrade_references(config)
    fault("after_companion_finalized")

    # 升级后用严格校验确认结构 100% 匹配新版 v8 且关键业务行数无损
    post_info = inspect_database(config.database)
    if post_info["status"] != "v8_current" or post_info["deployment_id"] != deployment_id:
        raise Problem("migration_failed", "升级后数据库未通过新版 v8 严格结构校验", 503)
    post_counts = _business_row_counts(config.database)
    _assert_business_row_counts(pre_counts, post_counts)

    state["stage"] = "completed"
    state["completed_at"] = now()
    state["post_upgrade_counts"] = post_counts
    state["post_upgrade_fingerprint"] = _database_content_fingerprint(config.database)
    write_json(state_path, state)
    return {
        "status": "upgraded",
        "deployment_id": deployment_id,
        "backup_database": str(backup_db),
    }


def rollback_upgrade(config, *, expected_deployment=None) -> dict:
    """将升级后的数据库与配套文件原子恢复到升级前（v7、v6 或 v5）一致备份；若新版已有任何写入或变更则拒绝静默回退。"""
    # 不存在升级状态时不提前创建目录或锁文件，防止污染未初始化空目录
    if not (config.data_dir / MIGRATION_STATE_FILENAME).is_file():
        raise Problem("rollback_unavailable", "未找到升级状态记录，无法自动回退", 409)
    with _migration_lock(config.data_dir):
        return _rollback_upgrade_locked(config, expected_deployment=expected_deployment)


# 保持既有调用方与测试导入名兼容
rollback_v5_upgrade = rollback_upgrade


def _rollback_upgrade_locked(config, *, expected_deployment=None) -> dict:
    state_path = config.data_dir / MIGRATION_STATE_FILENAME
    if not state_path.exists():
        raise Problem("rollback_unavailable", "未找到升级状态记录，无法自动回退", 409)
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            raise ValueError("Expected JSON object")
    except (OSError, ValueError) as exc:
        raise Problem("rollback_unavailable", "升级状态文件损坏，无法自动回退", 409) from exc
    if expected_deployment is not None and state.get("deployment_id") != expected_deployment:
        raise Problem("portable_binding", f"升级状态中的部署编号与预期不符\n{config.database}", 409)
    stage = state.get("stage")
    if stage == "rolled_back":
        return {"status": "already_rolled_back", "deployment_id": state.get("deployment_id")}
    if stage not in ("backup_verified", "db_upgraded", "completed"):
        raise Problem("rollback_unavailable", "升级状态包含未知阶段，已阻止回退以保护现场", 409)
    target_version = state.get("target_version")
    if target_version != db.SCHEMA_VERSION:
        raise Problem(
            "rollback_unavailable",
            f"升级记录目标版本（v{target_version}）与当前版本（v{db.SCHEMA_VERSION}）不符，已阻止回退以保护当前数据",
            409,
        )
    source_version = state.get("source_version", V5_SCHEMA_VERSION)
    expected_source_status = {
        V5_SCHEMA_VERSION: "v5_upgradeable",
        V6_SCHEMA_VERSION: "v6_upgradeable",
        V7_SCHEMA_VERSION: "v7_upgradeable",
    }.get(source_version)
    if expected_source_status is None:
        raise Problem(
            "rollback_unavailable", f"升级状态包含不受支持的源版本：{source_version}", 409
        )
    raw_backup = state.get("backup_database")
    if not isinstance(raw_backup, str) or not raw_backup:
        raise Problem(
            "rollback_unavailable",
            f"升级状态缺少 v{source_version} 备份路径，无法自动回退",
            409,
        )
    backup_db = Path(raw_backup)
    if not backup_db.is_file() or inspect_database(backup_db)["status"] != expected_source_status:
        raise Problem("rollback_unavailable", f"升级前 v{source_version} 备份缺失或已损坏", 409)
    companions = _verify_companion_backups(state.get("companion_backups", []))

    info = inspect_database(config.database)
    if info["status"] == "wal_recovery_required":
        raise Problem(
            "migration_wal_unclean",
            "检测到未收尾的 SQLite WAL 事务日志，无法确认升级后是否产生新数据，已阻止回退",
            409,
        )
    if info["deployment_id"] is not None and info["deployment_id"] != state.get("deployment_id"):
        raise Problem(
            "portable_binding", f"当前数据库的部署编号与升级记录不符\n{config.database}", 409
        )
    if stage == "completed":
        if info["status"] != "v8_current":
            raise Problem(
                "rollback_unavailable",
                "升级完成后当前数据库状态与记录不符，已阻止回退以保护现场",
                409,
            )
    elif info["status"] not in (expected_source_status, "v8_current"):
        raise Problem(
            "rollback_unavailable",
            "中断升级后的当前数据库状态不受支持，已阻止回退以保护现场",
            409,
        )
    if info["status"] == "v8_current":
        expected_fp = state.get("post_upgrade_fingerprint")
        if stage == "completed" and not expected_fp:
            raise Problem(
                "rollback_unavailable", "升级完成记录缺少数据指纹，无法确认是否安全回退", 409
            )
        if expected_fp and _database_content_fingerprint(config.database) != expected_fp:
            raise Problem(
                "rollback_blocked",
                "升级后数据库已有新增或变更记录，禁止静默回退丢弃数据",
                409,
            )
        if (
            state.get("post_upgrade_counts")
            and _business_row_counts(config.database) != state["post_upgrade_counts"]
        ):
            raise Problem(
                "rollback_blocked",
                "升级后已产生新的业务记录，禁止静默回退丢弃新增数据",
                409,
            )

    # 先将备份还原到同目录临时文件并完成完整性校验；若当前库处于 WAL 模式则先安全切回 DELETE 清除侧车再原子替换
    temp_restore = config.database.with_name(f".{config.database.name}.{uid()}.restore.tmp")
    try:
        _consistent_sqlite_backup(backup_db, temp_restore)
        if inspect_database(temp_restore)["status"] != expected_source_status:
            raise Problem(
                "rollback_unavailable",
                f"临时还原快照未通过 v{source_version} 结构校验",
                503,
            )
        if config.database.is_file() and (
            Path(str(config.database) + "-wal").exists()
            or Path(str(config.database) + "-shm").exists()
        ):
            with closing(sqlite3.connect(config.database)) as live_conn:
                live_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                live_conn.execute("PRAGMA journal_mode=DELETE")
        os.replace(temp_restore, config.database)
        for suffix in ("-wal", "-shm", "-journal"):
            sidecar = Path(str(config.database) + suffix)
            if sidecar.exists():
                sidecar.unlink()
    finally:
        if temp_restore.exists():
            temp_restore.unlink(missing_ok=True)

    _restore_companions(companions)

    state["stage"] = "rolled_back"
    state["rolled_back_at"] = now()
    write_json(state_path, state)
    return {"status": "rolled_back", "deployment_id": state.get("deployment_id")}
