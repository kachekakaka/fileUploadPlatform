from contextlib import closing
from copy import deepcopy
import json
from pathlib import Path
import sqlite3

import pytest
from sqlalchemy import insert, select
from sqlalchemy.exc import IntegrityError

from upload_platform.application.contracts import Manifest, Registration, Submission
from upload_platform.application.service import Service, normalized_request
from upload_platform.config import Config
from upload_platform.domain.core import Problem, canonical, now, uid
from upload_platform.infrastructure import database as db
from upload_platform.infrastructure.migration import (
    inspect_database,
    rollback_v5_upgrade,
    upgrade_v5_to_v6,
)

SCHEMA_V5_SQL = Path(__file__).parents[1] / "fixtures" / "schema-v5.sql"
SCHEMA_V1_SQL = Path(__file__).parents[1] / "fixtures" / "schema-v1.sql"


def _seed_v5_database(db_path: Path, work_dir: Path, v1_manifest: dict):
    """使用冻结的 0.2.0 schema-v5.sql 构造完整含历史数据的 v5 数据库。"""
    deployment_id = uid()
    at = now()
    fake_acct = uid()
    bili_acct = uid()
    inactive_acct = uid()
    root_id = uid()
    work_id = v1_manifest["work"]["id"]
    unit_id = uid()
    asset_v1 = uid()
    asset_v2 = uid()
    asset_cover = uid()
    asset_sub = uid()
    target_id = uid()
    ledger_id = uid()
    task_id = uid()
    worker_id = uid()
    attempt_id = uid()
    event_id = uid()
    schedule_id = uid()
    run_id = uid()
    run_work_id = uid()

    # 3 条历史 v5 幂等记录（分别对应 POST /works、POST /works/{id}/submit、POST /tasks/{id}/resubmit）
    key_register = uid()
    key_submit = uid()
    key_resubmit = uid()
    reg_model = Registration(directory=str(work_dir), manifest=deepcopy(v1_manifest))
    sub_model = Submission(directory=str(work_dir), manifest=deepcopy(v1_manifest))
    resub_model = Submission(directory=str(work_dir), manifest=deepcopy(v1_manifest))
    reg_req = canonical(normalized_request(reg_model))
    sub_req = canonical(normalized_request(sub_model))
    resub_req = canonical(normalized_request(resub_model))

    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.executescript(SCHEMA_V5_SQL.read_text(encoding="utf-8"))
        conn.execute(
            "INSERT INTO schema_version(id, version, deployment_id) VALUES ('core', 5, ?)",
            (deployment_id,),
        )
        conn.execute(
            "INSERT INTO accounts(id, platform, reference, display_name, status, concurrency_limit, remote_user_id, credential_reference, enabled, version) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (fake_acct, "fake", "fake-default", "Fake Account", "ACTIVE", 1, None, None, 1, 1),
        )
        conn.execute(
            "INSERT INTO accounts(id, platform, reference, display_name, status, concurrency_limit, remote_user_id, credential_reference, enabled, version) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (
                bili_acct,
                "bilibili",
                "bilibili:4242",
                "B站测试号",
                "ACTIVE",
                3,
                "4242",
                "4242-v1.json",
                1,
                2,
            ),
        )
        # 历史遗留 status='INACTIVE' 但 enabled=1，迁移后必须保守折叠为 enabled=0
        conn.execute(
            "INSERT INTO accounts(id, platform, reference, display_name, status, concurrency_limit, remote_user_id, credential_reference, enabled, version) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (inactive_acct, "fake", "legacy-inactive", "旧停用号", "INACTIVE", 1, None, None, 1, 1),
        )
        conn.execute(
            "INSERT INTO source_roots(id, directory) VALUES (?, ?)",
            (root_id, str(work_dir.resolve())),
        )
        public_manifest = Manifest.model_validate(v1_manifest).normalized()
        conn.execute(
            "INSERT INTO upload_works(id, root_id, manifest, manifest_path, config_version, source, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            (work_id, root_id, json.dumps(public_manifest), None, None, None, at, at),
        )
        conn.execute(
            "INSERT INTO upload_units(id, work_id, logical_id, mode, snapshot) VALUES (?,?,?,?,?)",
            (unit_id, work_id, "main", "multipart", json.dumps(public_manifest["upload_units"][0])),
        )
        for aid, lid, rel, role in [
            (asset_v1, "v1", "first.mp4", "videos"),
            (asset_v2, "v2", "second.mp4", "videos"),
            (asset_cover, "cover", "cover.jpg", "covers"),
            (asset_sub, "zh", "zh.srt", "subtitles"),
        ]:
            conn.execute(
                "INSERT INTO assets(id, work_id, root_id, logical_id, relative_path, role, size, mtime_ns) VALUES (?,?,?,?,?,?,?,?)",
                (aid, work_id, root_id, lid, rel, role, 17, 1000),
            )
        conn.execute(
            "INSERT INTO upload_unit_assets(id, unit_id, asset_id, position) VALUES (?,?,?,?)",
            (uid(), unit_id, asset_v1, 0),
        )
        conn.execute(
            "INSERT INTO upload_targets(id, unit_id, account_id, platform, enabled, options) VALUES (?,?,?,?,?,?)",
            (
                target_id,
                unit_id,
                bili_acct,
                "bilibili",
                1,
                json.dumps({"publish_mode": "self_only"}),
            ),
        )
        conn.execute(
            "INSERT INTO submission_ledger(id, work_id, unit_logical_id, mode, item_key, platform, account_id, current_task_id, round) VALUES (?,?,?,?,?,?,?,?,?)",
            (ledger_id, work_id, "main", "multipart", "group", "bilibili", bili_acct, None, 1),
        )
        conn.execute(
            "INSERT INTO tasks(id, work_id, unit_id, target_id, ledger_id, account_id, previous_task_id, submission_round, status, version, snapshot, execution_type, scheduled_at, max_lateness_seconds, retry_policy, attempt_count, next_attempt_at, current_attempt_id, fence, cancel_requested_at, created_at, updated_at, completed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                task_id,
                work_id,
                unit_id,
                target_id,
                ledger_id,
                bili_acct,
                None,
                1,
                "SUCCEEDED",
                3,
                json.dumps({"target": {"platform": "bilibili", "account": "bilibili:4242"}}),
                "immediate",
                at,
                86400,
                json.dumps({"max_attempts": 3, "retry_delays_seconds": [30, 120]}),
                1,
                at,
                None,
                1,
                None,
                at,
                at,
                at,
            ),
        )
        conn.execute(
            "UPDATE submission_ledger SET current_task_id=? WHERE id=?",
            (task_id, ledger_id),
        )
        conn.execute(
            "INSERT INTO workers(id, boot_id, pid, heartbeat_at, status) VALUES (?,?,?,?,?)",
            (worker_id, "boot-v5", 1234, at, "STOPPED"),
        )
        conn.execute(
            "INSERT INTO attempts(id, task_id, attempt_number, worker_id, status, phase, execution_id, fence, execution, permission_at, handed_off_at, exit_confirmed, host_sequence, result, error, recovery_owner, recovery_generation, recovery_expires, started_at, heartbeat_at, ended_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                attempt_id,
                task_id,
                1,
                worker_id,
                "SUCCEEDED",
                "finished",
                uid(),
                1,
                "{}",
                at,
                at,
                1,
                1,
                json.dumps({"outcome": "succeeded"}),
                None,
                None,
                0,
                None,
                at,
                at,
                at,
            ),
        )
        conn.execute("UPDATE tasks SET current_attempt_id=? WHERE id=?", (attempt_id, task_id))
        conn.execute(
            "INSERT INTO leases(id, scope, slot, attempt_id, generation, expires_at, released_at) VALUES (?,?,?,?,?,?,?)",
            (uid(), "account:" + bili_acct, 0, attempt_id, 1, at + 30, at),
        )
        conn.execute(
            "INSERT INTO receipts(id, task_id, attempt_id, source, fake, evidence, review_status, last_query_at, query_started_at, query_generation, query_error) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                uid(),
                task_id,
                attempt_id,
                "adapter",
                0,
                json.dumps({"aid": 1001, "bvid": "BV1xx"}),
                None,
                at,
                None,
                0,
                None,
            ),
        )
        conn.execute(
            "INSERT INTO collection_jobs(id, task_id, account_id, name, state, aid, bvid, season_id, match_count, add_sent, error, owner, due) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                uid(),
                task_id,
                bili_acct,
                "历史合集",
                "joined",
                1001,
                "BV1xx",
                888,
                1,
                1,
                None,
                None,
                at,
            ),
        )
        conn.execute(
            "INSERT INTO collection_creations(id, account_id, name, season_id) VALUES (?,?,?,?)",
            (uid(), bili_acct, "历史合集", 888),
        )
        conn.execute(
            "INSERT INTO events(id, aggregate_id, sequence, task_id, attempt_id, type, payload, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (event_id, task_id, 1, task_id, attempt_id, "task.succeeded", "{}", at),
        )
        conn.execute(
            "INSERT INTO outbox_events(id, event_id, published_at) VALUES (?,?,?)",
            (uid(), event_id, at),
        )
        conn.execute(
            "INSERT INTO account_maintenance(id, account_id, kind, status, generation, expected_mid, old_credential_reference, credential_reference, execution, result, error, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                uid(),
                bili_acct,
                "validate",
                "SUCCEEDED",
                1,
                "4242",
                "4242-v1.json",
                "4242-v1.json",
                "{}",
                json.dumps({"outcome": "succeeded"}),
                None,
                at,
                at,
            ),
        )
        conn.execute(
            "INSERT INTO schedules(id, version, enabled, config, next_fire_at, created_at) VALUES (?,?,?,?,?,?)",
            (schedule_id, 1, 1, json.dumps({"kind": "daily"}), at + 3600, at),
        )
        conn.execute(
            "INSERT INTO schedule_versions(id, schedule_id, version, config) VALUES (?,?,?,?)",
            (uid(), schedule_id, 1, json.dumps({"kind": "daily"})),
        )
        conn.execute(
            "INSERT INTO schedule_runs(id, schedule_id, version, planned_at, started_at, first_missed_at, merged_count, config, status, candidates, owner, generation, expires_at, error) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                run_id,
                schedule_id,
                1,
                at,
                at,
                at,
                1,
                json.dumps({"kind": "daily"}),
                "COMPLETED",
                "[]",
                None,
                1,
                None,
                None,
            ),
        )
        conn.execute(
            "INSERT INTO schedule_run_works(id, run_id, directory, work_id, status, error) VALUES (?,?,?,?,?,?)",
            (run_work_id, run_id, str(work_dir.resolve()), work_id, "DISPATCHED", None),
        )
        conn.execute(
            "INSERT INTO schedule_run_tasks(id, run_id, run_work_id, task_id, created) VALUES (?,?,?,?,?)",
            (uid(), run_id, run_work_id, task_id, 1),
        )
        for scope, k, req_str, resp in [
            ("POST:/works", key_register, reg_req, {"work_id": work_id, "root_id": root_id}),
            (
                f"POST:/works/{{work_id}}/submit:{work_id}",
                key_submit,
                sub_req,
                {"work_id": work_id, "tasks": [{"task_id": task_id, "submission_round": 1}]},
            ),
            (
                f"POST:/tasks/{{task_id}}/resubmit:{task_id}",
                key_resubmit,
                resub_req,
                {"work_id": work_id, "tasks": [{"task_id": task_id, "submission_round": 2}]},
            ),
        ]:
            conn.execute(
                'INSERT INTO idempotency_keys(id, scope, "key", request, http_status, response) VALUES (?,?,?,?,?,?)',
                (uid(), scope, k, req_str, 201, json.dumps(resp)),
            )
        conn.commit()

    return {
        "deployment_id": deployment_id,
        "work_id": work_id,
        "task_id": task_id,
        "bili_acct": bili_acct,
        "inactive_acct": inactive_acct,
        "keys": (key_register, key_submit, key_resubmit),
        "models": (reg_model, sub_model, resub_model),
    }


def test_v6_schema_constraints_baidu_account_and_shared_owner_leases(database):
    assert db.SCHEMA_VERSION == 6
    assert "status" not in db.accounts.c

    # 1. Valid Baidu account with concurrency=1 succeeds; invalid UID or concurrency>1 rejected
    baidu_id = uid()
    with database.transaction() as conn:
        conn.execute(
            insert(db.accounts).values(
                id=baidu_id,
                platform="baidu",
                reference="baidu:1516492853",
                display_name="百度主号",
                concurrency_limit=1,
                remote_user_id="1516492853",
                credential_reference="1516492853-v1.json",
            )
        )

    for bad in [
        {"reference": "baidu:2", "remote_user_id": "2", "concurrency_limit": 2},
        {"reference": "baidu:zero", "remote_user_id": "0", "concurrency_limit": 1},
        {"reference": "baidu:lead0", "remote_user_id": "0123", "concurrency_limit": 1},
        {"reference": "baidu:nocred", "remote_user_id": "999", "credential_reference": None},
        {"reference": "baidu:dup", "remote_user_id": "1516492853", "concurrency_limit": 1},
    ]:
        row = {
            "id": uid(),
            "platform": "baidu",
            "display_name": "非法号",
            "concurrency_limit": 1,
            "credential_reference": "ref.json",
            **bad,
        }
        with pytest.raises(IntegrityError), database.transaction() as conn:
            conn.execute(insert(db.accounts).values(**row))

    # 2. Task attempt and DirectoryOperation attempt share the exact same account slot mutex
    at = now()
    root_id, work_id, unit_id, target_id = uid(), uid(), uid(), uid()
    ledger_id, task_id, dir_ledger_id, dir_op_id = uid(), uid(), uid(), uid()
    worker_id, task_attempt_id, dir_attempt_id = uid(), uid(), uid()
    with database.transaction() as conn:
        conn.execute(insert(db.roots).values(id=root_id, directory=r"C:\tmp\v6"))
        conn.execute(
            insert(db.works).values(
                id=work_id, root_id=root_id, manifest={}, created_at=at, updated_at=at
            )
        )
        conn.execute(
            insert(db.units).values(
                id=unit_id, work_id=work_id, logical_id="u1", mode="file_set", snapshot={}
            )
        )
        conn.execute(
            insert(db.targets).values(
                id=target_id,
                unit_id=unit_id,
                account_id=baidu_id,
                platform="baidu",
                enabled=True,
                options={"remote_directory": "/备份", "conflict_policy": "fail"},
            )
        )
        conn.execute(
            insert(db.ledgers).values(
                id=ledger_id,
                work_id=work_id,
                unit_logical_id="u1",
                mode="file_set",
                item_key="f1",
                platform="baidu",
                account_id=baidu_id,
                round=1,
            )
        )
        conn.execute(
            insert(db.tasks).values(
                id=task_id,
                work_id=work_id,
                unit_id=unit_id,
                target_id=target_id,
                ledger_id=ledger_id,
                account_id=baidu_id,
                submission_round=1,
                status="QUEUED",
                version=1,
                snapshot={},
                execution_type="immediate",
                scheduled_at=at,
                max_lateness_seconds=86400,
                retry_policy={"max_attempts": 3, "retry_delays_seconds": [30, 120]},
                attempt_count=1,
                next_attempt_at=at,
                fence=1,
                created_at=at,
                updated_at=at,
            )
        )
        conn.execute(
            insert(db.directory_ledgers).values(
                id=dir_ledger_id,
                work_id=work_id,
                unit_logical_id="u1",
                directory_logical_id="d1",
                platform="baidu",
                account_id=baidu_id,
                round=1,
            )
        )
        conn.execute(
            insert(db.directory_operations).values(
                id=dir_op_id,
                work_id=work_id,
                unit_id=unit_id,
                target_id=target_id,
                ledger_id=dir_ledger_id,
                account_id=baidu_id,
                submission_round=1,
                logical_id="d1",
                remote_path="/备份/项目A",
                status="QUEUED",
                version=1,
                snapshot={},
                execution_type="immediate",
                scheduled_at=at,
                max_lateness_seconds=86400,
                retry_policy={"max_attempts": 3, "retry_delays_seconds": [30, 120]},
                attempt_count=1,
                next_attempt_at=at,
                fence=1,
                created_at=at,
                updated_at=at,
            )
        )
        conn.execute(
            insert(db.workers).values(
                id=worker_id, boot_id="boot", pid=1, heartbeat_at=at, status="RUNNING"
            )
        )
        conn.execute(
            insert(db.attempts).values(
                id=task_attempt_id,
                task_id=task_id,
                attempt_number=1,
                worker_id=worker_id,
                status="CREATED",
                phase="claimed",
                execution_id=uid(),
                fence=1,
                execution={},
                exit_confirmed=False,
                host_sequence=0,
                recovery_generation=0,
                started_at=at,
                heartbeat_at=at,
            )
        )
        conn.execute(
            insert(db.directory_attempts).values(
                id=dir_attempt_id,
                operation_id=dir_op_id,
                attempt_number=1,
                worker_id=worker_id,
                status="CREATED",
                phase="claimed",
                execution_id=uid(),
                fence=1,
                execution={},
                exit_confirmed=False,
                host_sequence=0,
                recovery_generation=0,
                started_at=at,
                heartbeat_at=at,
            )
        )
        conn.execute(
            insert(db.leases).values(
                id=uid(),
                scope="account:" + baidu_id,
                slot=0,
                owner_kind="directory_operation",
                attempt_id=None,
                directory_attempt_id=dir_attempt_id,
                generation=1,
                expires_at=at + 30,
            )
        )

    # A task cannot occupy the same account slot 0 while directory_operation holds it!
    with pytest.raises(IntegrityError), database.transaction() as conn:
        conn.execute(
            insert(db.leases).values(
                id=uid(),
                scope="account:" + baidu_id,
                slot=0,
                owner_kind="task",
                attempt_id=task_attempt_id,
                directory_attempt_id=None,
                generation=2,
                expires_at=at + 30,
            )
        )


def test_v5_one_step_upgrade_preserves_data_drops_status_and_replays_v1_requests(
    tmp_path, work_factory
):
    work_dir, v1_manifest = work_factory()
    cfg = Config(tmp_path / "upgrade-b")
    seeded = _seed_v5_database(cfg.database, work_dir, v1_manifest)
    block = (uid(), seeded["bili_acct"], "credential_invalid", "4242-v1.json", now())
    with closing(sqlite3.connect(cfg.database)) as conn:
        conn.execute("UPDATE accounts SET enabled=0 WHERE reference='fake-default'")
        conn.execute(
            "INSERT INTO account_blocks(id, account_id, reason, owner, created_at) VALUES (?,?,?,?,?)",
            block,
        )
        conn.commit()
    raw_before = cfg.database.read_bytes()

    # 1. Read-only inspect detects v5; Database.initialize() refuses un-upgraded v5 untouched
    assert inspect_database(cfg.database)["status"] == "v5_upgradeable"
    raw_db = db.Database(cfg)
    try:
        with pytest.raises(Problem) as exc:
            raw_db.initialize()
        assert exc.value.code == "unsupported_database"
    finally:
        raw_db.close()
    assert cfg.database.read_bytes() == raw_before

    # 2. Execute one-step v5 -> v6 upgrade
    result = upgrade_v5_to_v6(cfg)
    assert result["status"] == "upgraded"
    assert result["deployment_id"] == seeded["deployment_id"]
    backup_db = Path(result["backup_database"])
    assert backup_db.is_file()
    assert inspect_database(backup_db)["status"] == "v5_upgradeable"

    # 3. Strict v6 Database.initialize() now succeeds and preserves deployment_id & all v5 records
    upgraded_db = db.Database(cfg)
    try:
        dep_id = upgraded_db.initialize()
        assert dep_id == seeded["deployment_id"]
        with upgraded_db.read() as conn:
            cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(accounts)").all()}
            assert "status" not in cols
            assert "preferences" in cols
            inactive = db.get(conn, db.accounts, seeded["inactive_acct"])
            assert inactive["enabled"] is False
            manual = db.one(
                conn, select(db.accounts).where(db.accounts.c.reference == "fake-default")
            )
            assert manual["enabled"] is False
            bili = db.get(conn, db.accounts, seeded["bili_acct"])
            assert bili["enabled"] is True and bili["remote_user_id"] == "4242"
            assert conn.exec_driver_sql(
                "SELECT id, account_id, reason, owner, created_at FROM account_blocks"
            ).all() == [block]
            assert len(db.many(conn, select(db.collection_jobs))) == 1
            assert len(db.many(conn, select(db.collection_creations))) == 1
            assert len(db.many(conn, select(db.receipts))) == 1
            leases = db.many(conn, select(db.leases))
            assert len(leases) == 1 and leases[0]["owner_kind"] == "task"
            maint = db.many(conn, select(db.account_maintenance))
            assert len(maint) == 1 and maint[0]["platform"] == "bilibili"

        # 4. A33: Move away original files, then replay all 3 legacy v1 POST requests cleanly!
        work_dir.rename(work_dir.with_name(work_dir.name + "-moved"))
        svc = Service(upgraded_db)
        key_reg, key_sub, key_resub = seeded["keys"]
        reg_model, sub_model, resub_model = seeded["models"]

        st1, r1 = svc.registration(key_reg, reg_model)
        assert st1 == 201 and r1["work_id"] == seeded["work_id"]
        st2, r2 = svc.submit(seeded["work_id"], key_sub, sub_model)
        assert st2 == 201 and r2["tasks"][0]["task_id"] == seeded["task_id"]
        st3, r3 = svc.submit(seeded["work_id"], key_resub, resub_model, previous=seeded["task_id"])
        assert st3 == 201 and r3["tasks"][0]["submission_round"] == 2

        # Materially different request with same key still returns 409 idempotency_conflict
        altered = deepcopy(v1_manifest)
        altered["work"]["title"] = "篡改标题"
        with pytest.raises(Problem) as conflict:
            svc.registration(key_reg, Registration(directory=str(work_dir), manifest=altered))
        assert conflict.value.status == 409 and conflict.value.code == "idempotency_conflict"
    finally:
        upgraded_db.close()


def test_v5_upgrade_rejects_v1_and_foreign_databases_untouched(tmp_path):
    # v1 database
    cfg_v1 = Config(tmp_path / "v1")
    cfg_v1.data_dir.mkdir(parents=True)
    with closing(sqlite3.connect(cfg_v1.database)) as conn:
        conn.executescript(SCHEMA_V1_SQL.read_text(encoding="utf-8"))
        conn.execute("INSERT INTO schema_version VALUES ('core', 1)")
        conn.commit()
    before_v1 = cfg_v1.database.read_bytes()
    with pytest.raises(Problem) as exc:
        upgrade_v5_to_v6(cfg_v1)
    assert exc.value.code == "unsupported_database"
    assert cfg_v1.database.read_bytes() == before_v1

    # Foreign database
    cfg_foreign = Config(tmp_path / "foreign")
    cfg_foreign.data_dir.mkdir(parents=True)
    with closing(sqlite3.connect(cfg_foreign.database)) as conn:
        conn.execute("CREATE TABLE other (x INTEGER)")
        conn.execute("INSERT INTO other VALUES (1)")
        conn.commit()
    before_foreign = cfg_foreign.database.read_bytes()
    with pytest.raises(Problem) as exc2:
        upgrade_v5_to_v6(cfg_foreign)
    assert exc2.value.code == "unsupported_database"
    assert cfg_foreign.database.read_bytes() == before_foreign


def test_v5_upgrade_unfinished_crash_recovery_and_rollback(tmp_path, work_factory):
    work_dir, v1_manifest = work_factory()
    cfg = Config(tmp_path / "crash-recover")
    seeded = _seed_v5_database(cfg.database, work_dir, v1_manifest)

    def inject_crash(stage):
        if stage == "after_db_upgraded":
            raise RuntimeError("simulated power loss before finalizing companion files")

    with pytest.raises(RuntimeError):
        upgrade_v5_to_v6(cfg, fault=inject_crash)

    # Normal Database.initialize() must refuse to start while migration-state is unfinished!
    blocked_db = db.Database(cfg)
    try:
        with pytest.raises(Problem) as exc:
            blocked_db.initialize()
        assert exc.value.code == "migration_incomplete"
    finally:
        blocked_db.close()

    # Re-running upgrade_v5_to_v6 safely finishes the unfinished migration idempotently
    finished = upgrade_v5_to_v6(cfg)
    assert finished["status"] == "finalized"
    assert finished["deployment_id"] == seeded["deployment_id"]

    # Rollback succeeds before any new v6 business writes exist
    rolled = rollback_v5_upgrade(cfg)
    assert rolled["status"] == "rolled_back"
    assert inspect_database(cfg.database)["status"] == "v5_upgradeable"

    # Re-upgrade, add a new v6 row, then rollback must refuse to silently drop new data
    upgrade_v5_to_v6(cfg)
    live = db.Database(cfg)
    try:
        live.initialize()
        with live.transaction() as conn:
            conn.execute(
                insert(db.accounts).values(
                    id=uid(),
                    platform="baidu",
                    reference="baidu:777",
                    display_name="新百度号",
                    concurrency_limit=1,
                    remote_user_id="777",
                    credential_reference="777-v1.json",
                )
            )
    finally:
        live.close()
    with pytest.raises(Problem) as rb_exc:
        rollback_v5_upgrade(cfg)
    assert rb_exc.value.code == "rollback_blocked"


def test_v5_upgrade_crash_after_sql_commit_companions_active_worker_lock_and_inplace_update(
    tmp_path, work_factory
):
    from upload_platform.adapters.bilibili.config import EngineConfig
    from upload_platform.infrastructure.migration import _migration_lock

    work_dir, v1_manifest = work_factory()
    bili_private = tmp_path / "bili-private"
    bili_private.mkdir(parents=True)
    (bili_private / "4242-v1.json").write_text('{"cred":"v5-orig"}', encoding="utf-8")
    bili_cfg = EngineConfig(
        executable=tmp_path / "bue.exe",
        build_id="bue-test",
        capabilities_file=tmp_path / "bue-caps.json",
        state_root=bili_private,
    )
    cfg = Config(tmp_path / "upgrade-hardened", bilibili=bili_cfg)
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    (cfg.data_dir / "engine.json").write_text('{"build":"v5-engine"}', encoding="utf-8")
    seeded = _seed_v5_database(cfg.database, work_dir, v1_manifest)

    # 1. Active v5 worker execution blocks upgrade leaving DB untouched
    active_attempt = uid()
    with closing(sqlite3.connect(cfg.database)) as conn:
        conn.execute(
            "INSERT INTO attempts(id, task_id, attempt_number, worker_id, status, phase, execution_id, fence, execution, permission_at, handed_off_at, exit_confirmed, host_sequence, result, error, recovery_owner, recovery_generation, recovery_expires, started_at, heartbeat_at, ended_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                active_attempt,
                seeded["task_id"],
                2,
                conn.execute("SELECT id FROM workers LIMIT 1").fetchone()[0],
                "RUNNING",
                "running",
                uid(),
                2,
                "{}",
                now(),
                now(),
                0,
                1,
                None,
                None,
                None,
                0,
                None,
                now(),
                now(),
                None,
            ),
        )
        conn.execute(
            "INSERT INTO leases(id, scope, slot, attempt_id, generation, expires_at, released_at) VALUES (?,?,?,?,?,?,?)",
            (uid(), "task:" + seeded["task_id"], 0, active_attempt, 2, now() + 300, None),
        )
        conn.commit()
    before_active = cfg.database.read_bytes()
    with pytest.raises(Problem) as active_exc:
        upgrade_v5_to_v6(cfg)
    assert active_exc.value.code == "migration_active_worker"
    assert cfg.database.read_bytes() == before_active

    # Clean up the simulated active attempt/lease so upgrade can proceed
    with closing(sqlite3.connect(cfg.database)) as conn:
        conn.execute("DELETE FROM leases WHERE attempt_id=?", (active_attempt,))
        conn.execute("DELETE FROM attempts WHERE id=?", (active_attempt,))
        conn.commit()

    # 2. Concurrent migration.lock blocks duplicate upgrade
    with _migration_lock(cfg.data_dir):
        with pytest.raises(Problem) as lock_exc:
            upgrade_v5_to_v6(cfg)
        assert lock_exc.value.code == "migration_busy"

    # 3. Crash IMMEDIATELY after SQL COMMIT (while migration-state still says backup_verified!)
    def crash_after_commit(stage):
        if stage == "after_sql_commit":
            raise RuntimeError("power loss immediately after COMMIT")

    with pytest.raises(RuntimeError):
        upgrade_v5_to_v6(cfg, fault=crash_after_commit)

    # Normal startup still refuses while state file is unfinished
    blocked = db.Database(cfg)
    try:
        with pytest.raises(Problem) as inc_exc:
            blocked.initialize()
        assert inc_exc.value.code == "migration_incomplete"
    finally:
        blocked.close()

    # Retry safely detects v6_current + backup_verified and finalizes without losing backup!
    finished = upgrade_v5_to_v6(cfg)
    assert finished["status"] == "finalized"
    assert finished["deployment_id"] == seeded["deployment_id"]

    # 4. Mutate companion files post-upgrade and verify rollback restores BOTH DB and companions
    (cfg.data_dir / "engine.json").write_text('{"build":"v6-mutated"}', encoding="utf-8")
    (bili_private / "4242-v1.json").write_text('{"cred":"v6-mutated"}', encoding="utf-8")
    (bili_private / "extra-v6.json").write_text('{"extra":1}', encoding="utf-8")
    rolled = rollback_v5_upgrade(cfg)
    assert rolled["status"] == "rolled_back"
    assert json.loads((cfg.data_dir / "engine.json").read_text(encoding="utf-8")) == {
        "build": "v5-engine"
    }
    assert json.loads((bili_private / "4242-v1.json").read_text(encoding="utf-8")) == {
        "cred": "v5-orig"
    }
    assert not (bili_private / "extra-v6.json").exists()

    # 5. Re-upgrade, perform an IN-PLACE UPDATE (row counts unchanged!), verify rollback is blocked!
    upgrade_v5_to_v6(cfg)
    with closing(sqlite3.connect(cfg.database)) as conn:
        conn.execute(
            "UPDATE tasks SET status='FAILED' WHERE id=?",
            (seeded["task_id"],),
        )
        conn.commit()
    with pytest.raises(Problem) as update_rb_exc:
        rollback_v5_upgrade(cfg)
    assert update_rb_exc.value.code == "rollback_blocked"
